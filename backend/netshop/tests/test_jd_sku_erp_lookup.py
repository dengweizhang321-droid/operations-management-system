"""Exact SKU商家编码 -> ERP goods/combo lookup: no fuzzy matching, no guesses."""
from __future__ import annotations

import hashlib
from unittest.mock import patch

from django.db.models import F
from django.test import TestCase
from django.utils import timezone

from erp_reference.models import ErpComboItem, ErpProductMaster, ErpReferenceImportBatch
from sales.auth import Principal
from sales.models import SalesDataRevision

from netshop.errors import NetshopApiError
from netshop.jd_sku_erp_lookup import read_jd_sku_erp_lookup, validate_lookup_query
from netshop.models import NetshopDataRevision, NetshopImportBatch, NetshopRow


class JdSkuErpLookupTests(TestCase):
    def setUp(self):
        NetshopDataRevision.objects.update_or_create(domain="netshop", defaults={"revision": 1, "source_digest": "a" * 64})
        SalesDataRevision.objects.update_or_create(domain="erp", defaults={"revision": 1, "source_digest": "b" * 64})
        self.principal = Principal("buyer@example.test", "Synthetic", "viewer", None)
        self.batch_counter = 0
        self.erp_batch_counter = 0

    def tearDown(self):
        NetshopDataRevision.objects.filter(domain="netshop").update(revision=F("revision") + 1, source_digest=hashlib.sha256(self.id().encode()).hexdigest())
        SalesDataRevision.objects.filter(domain="erp").update(revision=F("revision") + 1, source_digest=hashlib.sha256((self.id() + "erp").encode()).hexdigest())

    def erp_batch(self):
        self.erp_batch_counter += 1
        batch_id = f"erp-batch-{self.erp_batch_counter}"
        ErpReferenceImportBatch.objects.create(
            id=batch_id, source_key="products", source_label="ERP货品", file_name="erp.xlsx",
            file_size_bytes=1, file_hash=f"{self.erp_batch_counter:064x}", raw_file_hash="c" * 64,
            content_hash="d" * 64, scope_key="e" * 64, sheet_name="Sheet1", status="completed",
            row_count=1, completed_at=timezone.now(),
        )
        return batch_id

    def master_batch(self, *, shop="京东旗舰店", snapshot="2026-11-01", status="completed", row_count=0, completed_at=None):
        self.batch_counter += 1
        batch_id = f"master-batch-{self.batch_counter}"
        NetshopImportBatch.objects.create(
            id=batch_id, source="jd_product_master", dataset="product_master", platform="京东",
            shop_name=shop, file_name="master.xlsx", file_size_bytes=1,
            file_hash=f"{self.batch_counter:064x}", raw_file_hash="f" * 64, content_hash="1" * 64,
            scope_key="2" * 64, status=status, row_count=row_count, snapshot_date=snapshot,
            created_at=timezone.now().isoformat(), completed_at=completed_at or timezone.now().isoformat(),
        )
        return batch_id

    def master_row(self, *, sku_id, shop="京东旗舰店", batch_id=None, merchant_code="ERP-001", snapshot="2026-11-01", raw_extra=None):
        # Every row created under a batch_id must be reflected in that
        # batch's declared row_count, or the lookup's catalog-identity row
        # count check (mirroring query.py product_catalog) will fail closed.
        batch_id = batch_id or self.master_batch(shop=shop, snapshot=snapshot)
        NetshopImportBatch.objects.filter(id=batch_id).update(row_count=F("row_count") + 1)
        raw_json = {} if raw_extra is None else dict(raw_extra)
        if merchant_code is not None:
            raw_json["SKU商家编码"] = merchant_code
        self.batch_counter += 1
        NetshopRow.objects.create(
            source_row_key=f"master-row-{self.batch_counter}", source_row_hash=f"{self.batch_counter:064x}",
            first_import_batch_id=batch_id, last_import_batch_id=batch_id, source_row_number=2,
            source="jd_product_master", dataset="product_master", platform="京东", shop_name=shop,
            snapshot_date=snapshot, product_code=f"SPU-{sku_id}", product_name="饮水机",
            sku_id=sku_id, spu_id=f"SPU-{sku_id}", metrics_json={}, raw_json=raw_json,
            created_at=timezone.now().isoformat(), updated_at=timezone.now().isoformat(),
        )
        return batch_id

    def lookup(self, sku_ids, shop_name=None):
        spec = validate_lookup_query(sku_ids, shop_name)
        return read_jd_sku_erp_lookup(spec)

    # ---- validation ----

    def test_rejects_empty_list(self):
        with self.assertRaises(NetshopApiError):
            validate_lookup_query([], None)

    def test_rejects_more_than_twenty(self):
        with self.assertRaises(NetshopApiError):
            validate_lookup_query([str(i) for i in range(21)], None)

    def test_rejects_non_numeric_sku(self):
        with self.assertRaises(NetshopApiError):
            validate_lookup_query(["12a34"], None)

    def test_rejects_fullwidth_digit_sku(self):
        # isdigit() would accept full-width digits (e.g. "１２３"); the
        # pattern must stay ASCII-only, matching the Worker-side schema.
        with self.assertRaises(NetshopApiError):
            validate_lookup_query(["１２３"], None)

    def test_rejects_duplicate_sku(self):
        with self.assertRaises(NetshopApiError):
            validate_lookup_query(["111", "111"], None)

    def test_rejects_too_long_sku(self):
        with self.assertRaises(NetshopApiError):
            validate_lookup_query(["1" * 21], None)

    def test_rejects_blank_shop_name(self):
        with self.assertRaises(NetshopApiError):
            validate_lookup_query(["111"], "   ")

    # ---- goods ----

    def test_goods_exact_match(self):
        ErpProductMaster.objects.create(
            product_code="ERP-001", product_name="家用净水器", specification="标准版",
            barcode="690000000111", source_row_number=1, last_import_batch_id=self.erp_batch(),
            created_at="2026-10-01T00:00:00Z", updated_at="2026-10-01T00:00:00Z",
        )
        self.master_row(sku_id="1001001", merchant_code="ERP-001")
        result = self.lookup(["1001001"])
        self.assertEqual(len(result["results"]), 1)
        row = result["results"][0]
        self.assertEqual(row["status"], "goods")
        self.assertEqual(row["erpProductCode"], "ERP-001")
        self.assertEqual(row["erpProductName"], "家用净水器")
        self.assertEqual(row["specification"], "标准版")
        self.assertEqual(row["barcode"], "690000000111")
        self.assertIsNotNone(row["erpSource"])
        self.assertIsNotNone(row["masterSnapshot"])
        self.assertEqual(row["masterSnapshot"]["shopName"], "京东旗舰店")

    def test_goods_match_trims_whitespace(self):
        ErpProductMaster.objects.create(
            product_code="ERP-002", product_name="商用饮水机", source_row_number=1,
            last_import_batch_id=self.erp_batch(), created_at="x", updated_at="x",
        )
        self.master_row(sku_id="1001002", merchant_code="  ERP-002  ")
        result = self.lookup(["1001002"])
        self.assertEqual(result["results"][0]["status"], "goods")
        self.assertEqual(result["results"][0]["erpProductCode"], "ERP-002")

    # ---- combo ----

    def test_combo_exact_match_lists_children(self):
        batch_id = self.erp_batch()
        ErpComboItem.objects.create(parent_code="COMBO-1", parent_name="开水器套装", child_code="CHILD-A",
            child_name="开水器", child_quantity_milli=1000, source_row_number=1, last_import_batch_id=batch_id)
        ErpComboItem.objects.create(parent_code="COMBO-1", parent_name="开水器套装", child_code="CHILD-B",
            child_name="底座", child_quantity_milli=2000, source_row_number=2, last_import_batch_id=batch_id)
        self.master_row(sku_id="2002002", merchant_code="COMBO-1")
        result = self.lookup(["2002002"])
        row = result["results"][0]
        self.assertEqual(row["status"], "combo")
        self.assertEqual(row["erpComboCode"], "COMBO-1")
        self.assertEqual(row["erpComboName"], "开水器套装")
        children = {child["erpProductCode"]: child for child in row["children"]}
        self.assertEqual(children["CHILD-A"]["quantity"], 1.0)
        self.assertEqual(children["CHILD-B"]["quantity"], 2.0)
        self.assertEqual(children["CHILD-A"]["erpProductName"], "开水器")

    def test_goods_takes_priority_over_combo_when_both_exist(self):
        # Exact-match priority: goods lookup always runs first (see
        # jd_sku_erp_lookup._read_once); a merchant code should not resolve
        # to a combo once it is also a direct ERP product_code.
        batch_id = self.erp_batch()
        ErpProductMaster.objects.create(product_code="DUAL-1", product_name="双重身份货品",
            source_row_number=1, last_import_batch_id=batch_id, created_at="x", updated_at="x")
        ErpComboItem.objects.create(parent_code="DUAL-1", parent_name="不应命中的组合", child_code="CHILD-X",
            child_name="子件", child_quantity_milli=1000, source_row_number=1, last_import_batch_id=batch_id)
        self.master_row(sku_id="3003003", merchant_code="DUAL-1")
        result = self.lookup(["3003003"])
        self.assertEqual(result["results"][0]["status"], "goods")

    # ---- not found / missing code / missing sku ----

    def test_not_found_in_erp_returns_raw_merchant_code(self):
        self.master_row(sku_id="4004004", merchant_code="NOPE-404")
        result = self.lookup(["4004004"])
        row = result["results"][0]
        self.assertEqual(row["status"], "not_found_in_erp")
        self.assertEqual(row["merchantCode"], "NOPE-404")

    def test_no_merchant_code_when_field_blank(self):
        self.master_row(sku_id="5005005", merchant_code="   ")
        result = self.lookup(["5005005"])
        self.assertEqual(result["results"][0]["status"], "no_merchant_code")

    def test_no_merchant_code_when_field_absent(self):
        self.master_row(sku_id="5005006", merchant_code=None)
        result = self.lookup(["5005006"])
        self.assertEqual(result["results"][0]["status"], "no_merchant_code")

    def test_catalog_code_fallback_fields_are_not_used(self):
        # Even though 商品编码/商家SKU/商家编码 are accepted aliases elsewhere
        # (analysis.py / catalog_filters.py), this tool must read only
        # "SKU商家编码"; other aliases must not produce a match.
        ErpProductMaster.objects.create(product_code="ALIAS-1", product_name="不应命中",
            source_row_number=1, last_import_batch_id=self.erp_batch(), created_at="x", updated_at="x")
        self.master_row(sku_id="6006006", merchant_code=None, raw_extra={"商家SKU": "ALIAS-1", "商品编码": "ALIAS-1", "商家编码": "ALIAS-1"})
        result = self.lookup(["6006006"])
        self.assertEqual(result["results"][0]["status"], "no_merchant_code")

    def test_sku_not_in_master_when_shop_has_a_snapshot_but_not_this_sku(self):
        self.master_row(sku_id="7007007", merchant_code="X")
        result = self.lookup(["0000000"])
        row = result["results"][0]
        self.assertEqual(row["status"], "sku_not_in_master")
        self.assertIsNone(row["masterSnapshot"])
        self.assertIn("note", row)

    def test_no_master_snapshot_when_no_completed_batch_exists_at_all(self):
        result = self.lookup(["7007007"])
        self.assertEqual(result["status"], "no_master_snapshot")
        self.assertEqual(result["results"], [])
        self.assertEqual(result["searchedShops"], [])
        self.assertIn("note", result)

    def test_no_master_snapshot_when_named_shop_has_no_completed_batch(self):
        # A different shop has a snapshot, but the requested shopName has none.
        self.master_row(sku_id="7007007", shop="京东旗舰店", merchant_code="X")
        result = self.lookup(["7007007"], shop_name="京东自营店")
        self.assertEqual(result["status"], "no_master_snapshot")
        self.assertEqual(result["results"], [])

    def test_stale_batch_row_is_invisible_once_a_newer_batch_exists_for_the_shop(self):
        # A row published under a shop's older batch must not surface once a
        # newer completed batch exists for that shop: _latest_master_batches
        # (reusing query._latest_batches, the same helper the product catalog
        # uses) always selects the newest batch per shop, so the stale row's
        # SKU is simply absent from the current snapshot.
        stale_batch = self.master_batch(shop="京东旗舰店", snapshot="2026-01-01")
        self.master_row(sku_id="7007008", shop="京东旗舰店", batch_id=stale_batch, merchant_code="X", snapshot="2026-01-01")
        # Newer completed batch for the same shop supersedes the stale one;
        # it has its own (different) SKU, so 7007008 is absent from it.
        newer_batch = self.master_batch(shop="京东旗舰店", snapshot="2026-11-01")
        self.master_row(sku_id="9999999", shop="京东旗舰店", batch_id=newer_batch, merchant_code="Y", snapshot="2026-11-01")
        result = self.lookup(["7007008"])
        self.assertEqual(result["results"][0]["status"], "sku_not_in_master")

    def test_selects_same_batch_as_product_catalog_when_backfilled_snapshot_is_older(self):
        # query.product_catalog's _latest_batches orders by -completed_at (not
        # -snapshot_date). A later-completed backfill of an earlier calendar
        # snapshot_date must not make this tool disagree with the catalog
        # about which batch is "current".
        from datetime import timedelta
        earlier_completed = timezone.now() - timedelta(days=1)
        later_completed = timezone.now()
        newer_snapshot_batch = self.master_batch(shop="京东旗舰店", snapshot="2026-11-05", completed_at=earlier_completed.isoformat())
        self.master_row(sku_id="7007011", shop="京东旗舰店", batch_id=newer_snapshot_batch, merchant_code="FROM-NEWER-SNAPSHOT")
        backfilled_older_snapshot_batch = self.master_batch(shop="京东旗舰店", snapshot="2026-10-01", completed_at=later_completed.isoformat())
        self.master_row(sku_id="7007012", shop="京东旗舰店", batch_id=backfilled_older_snapshot_batch, merchant_code="FROM-BACKFILL")
        result = self.lookup(["7007011", "7007012"])
        statuses = {row["skuId"]: row["status"] for row in result["results"]}
        # The batch with the later completed_at (the backfill) is selected
        # regardless of its older snapshot_date, so its own SKU resolves...
        self.assertEqual(statuses["7007012"], "not_found_in_erp")
        # ...and the superseded batch's SKU is absent from the snapshot.
        self.assertEqual(statuses["7007011"], "sku_not_in_master")

    def test_incomplete_snapshot_row_count_mismatch_returns_503(self):
        batch_id = self.master_batch(shop="京东旗舰店", snapshot="2026-11-01", row_count=5)
        self.master_row(sku_id="7007009", shop="京东旗舰店", batch_id=batch_id, merchant_code="X")
        # master_row already bumped row_count by 1 (to 6); force it back down
        # to simulate a batch whose declared row_count no longer matches the
        # facts actually published under it (the same inconsistency
        # query.product_catalog guards against).
        NetshopImportBatch.objects.filter(id=batch_id).update(row_count=99)
        with self.assertRaises(NetshopApiError) as caught:
            self.lookup(["7007009"])
        self.assertEqual(caught.exception.status, 503)

    def test_revision_changing_between_before_and_after_read_returns_503(self):
        self.master_row(sku_id="7007010", merchant_code="ERP-001")
        import netshop.jd_sku_erp_lookup as module
        calls = {"count": 0}

        def changing_revision():
            calls["count"] += 1
            return (f"rev-{calls['count']}", "erp-rev")

        with patch.object(module, "_combined_revision", side_effect=changing_revision):
            with self.assertRaises(NetshopApiError) as caught:
                read_jd_sku_erp_lookup(validate_lookup_query(["7007010"], None))
        self.assertEqual(caught.exception.status, 503)

    # ---- multi-shop ----

    def test_multi_shop_returns_all_when_shop_name_omitted(self):
        self.master_row(sku_id="8008008", shop="京东旗舰店", merchant_code="ERP-A")
        self.master_row(sku_id="8008008", shop="京东自营店", merchant_code="ERP-B")
        result = self.lookup(["8008008"])
        shops = {row["shopName"] for row in result["results"]}
        self.assertEqual(shops, {"京东旗舰店", "京东自营店"})

    def test_single_shop_filter_limits_to_named_shop(self):
        self.master_row(sku_id="9009009", shop="京东旗舰店", merchant_code="ERP-A")
        self.master_row(sku_id="9009009", shop="京东自营店", merchant_code="ERP-B")
        result = self.lookup(["9009009"], shop_name="京东自营店")
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["shopName"], "京东自营店")

    def test_multiple_sku_ids_each_get_own_result(self):
        ErpProductMaster.objects.create(product_code="ERP-010", product_name="货品010",
            source_row_number=1, last_import_batch_id=self.erp_batch(), created_at="x", updated_at="x")
        batch_id = self.master_batch()
        self.master_row(sku_id="1111001", batch_id=batch_id, merchant_code="ERP-010")
        self.master_row(sku_id="1111002", batch_id=batch_id, merchant_code=None)
        result = self.lookup(["1111001", "1111002", "1111003"])
        statuses = {row["skuId"]: row["status"] for row in result["results"]}
        self.assertEqual(statuses["1111001"], "goods")
        self.assertEqual(statuses["1111002"], "no_merchant_code")
        self.assertEqual(statuses["1111003"], "sku_not_in_master")


class JdSkuErpLookupShopScopeTests(TestCase):
    """Role/platform scope filtering follows the same contract as _platforms
    in views.py: a京东-only or empty platform scope must reject the request
    before any row is read."""

    def setUp(self):
        NetshopDataRevision.objects.update_or_create(domain="netshop", defaults={"revision": 1, "source_digest": "a" * 64})
        SalesDataRevision.objects.update_or_create(domain="erp", defaults={"revision": 1, "source_digest": "b" * 64})

    def tearDown(self):
        NetshopDataRevision.objects.filter(domain="netshop").update(revision=F("revision") + 1, source_digest=hashlib.sha256(self.id().encode()).hexdigest())
        SalesDataRevision.objects.filter(domain="erp").update(revision=F("revision") + 1, source_digest=hashlib.sha256((self.id() + "erp").encode()).hexdigest())

    def test_platform_scope_without_jd_is_rejected(self):
        from netshop.views import _platforms
        principal = Principal("tmall-only@example.test", "Synthetic", "operator", {"platforms": ["天猫"]})
        with self.assertRaises(NetshopApiError):
            _platforms(principal, ["京东"])

    def test_empty_platform_scope_is_rejected(self):
        from netshop.views import _platforms
        principal = Principal("no-scope@example.test", "Synthetic", "operator", {"platforms": []})
        with self.assertRaises(NetshopApiError):
            _platforms(principal, ["京东"])

    def test_platform_scope_with_jd_is_allowed(self):
        from netshop.views import _platforms
        principal = Principal("jd-only@example.test", "Synthetic", "operator", {"platforms": ["京东"]})
        self.assertEqual(_platforms(principal, ["京东"]), ["京东"])

    def test_unscoped_principal_is_allowed(self):
        from netshop.views import _platforms
        principal = Principal("admin@example.test", "Synthetic", "admin", None)
        self.assertEqual(_platforms(principal, ["京东"]), ["京东"])


class JdSkuErpLookupPermissionTests(TestCase):
    def tearDown(self):
        NetshopDataRevision.objects.filter(domain="netshop").update(
            revision=F("revision") + 1,
            source_digest=hashlib.sha256(self.id().encode()).hexdigest(),
        )
        SalesDataRevision.objects.filter(domain="erp").update(
            revision=F("revision") + 1,
            source_digest=hashlib.sha256((self.id() + "erp").encode()).hexdigest(),
        )

    def test_migration_0007_grants_match_runtime_permission_helper(self):
        import importlib
        from netshop import jd_sku_erp_lookup_permissions as perms

        mig = importlib.import_module("netshop.migrations.0007_jd_sku_erp_lookup_reader_grants")
        self.assertEqual(mig.ROLE, "teruisi_netshop_reader")
        self.assertEqual(mig.GRANTS, perms._TABLES)

    def test_validate_jd_sku_erp_lookup_read_checks_every_column(self):
        from netshop.jd_sku_erp_lookup_permissions import _TABLES, validate_jd_sku_erp_lookup_read

        total_cols = sum(len(cols) for _, cols in _TABLES)

        class FakeCursor:
            def __init__(self, fail_on: int | None = None):
                self.calls = 0
                self.fail_on = fail_on

            def execute(self, sql, params):
                self.calls += 1

            def fetchone(self):
                return (False,) if self.fail_on == self.calls else (True,)

        ok_cur = FakeCursor()
        validate_jd_sku_erp_lookup_read(ok_cur)
        self.assertEqual(ok_cur.calls, total_cols)

        bad_cur = FakeCursor(fail_on=total_cols)
        with self.assertRaises(ValueError):
            validate_jd_sku_erp_lookup_read(bad_cur)

    def test_pg_least_privilege_netshop_reader_executes_goods_and_combo_lookup(self):
        from django.db import connection, transaction

        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL-only least-privilege role verification")

        from netshop.jd_sku_erp_lookup_permissions import (
            grant_jd_sku_erp_lookup_read,
            validate_jd_sku_erp_lookup_read,
        )

        NetshopDataRevision.objects.update_or_create(
            domain="netshop", defaults={"revision": 1, "source_digest": "a" * 64}
        )
        SalesDataRevision.objects.update_or_create(
            domain="erp", defaults={"revision": 2, "source_digest": "b" * 64}
        )
        erp_batch = ErpReferenceImportBatch.objects.create(
            id="erp-acl-batch-1",
            source_key="goods",
            source_label="货品档案",
            file_name="goods.xlsx",
            file_size_bytes=128,
            file_hash="1" * 64,
            raw_file_hash="2" * 64,
            content_hash="3" * 64,
            scope_key="goods",
            sheet_name="Sheet1",
            status="completed",
            row_count=1,
            actor_email="secret@example.test",
        )
        ErpProductMaster.objects.create(
            product_code="ERP-ACL-001",
            product_name="最小权限测试货品",
            specification="30L",
            barcode="690000000001",
            source_row_number=1,
            last_import_batch_id=erp_batch.id,
            created_at="2026-12-24T00:00:00Z",
            updated_at="2026-12-24T00:00:00Z",
        )
        ErpComboItem.objects.create(
            parent_code="ERP-ACL-COMBO",
            parent_name="最小权限组合装",
            child_code="ERP-ACL-001",
            child_name="最小权限测试货品",
            child_quantity_milli=2000,
            source_row_number=1,
            last_import_batch_id=erp_batch.id,
        )
        ns_batch = NetshopImportBatch.objects.create(
            id="ns-acl-batch-1",
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop_name="京东旗舰店",
            snapshot_date="2026-12-24",
            file_name="master.xlsx",
            file_size_bytes=128,
            file_hash="4" * 64,
            raw_file_hash="5" * 64,
            content_hash="6" * 64,
            scope_key="jd:master",
            sheet_name="Sheet1",
            status="completed",
            row_count=2,
        )
        NetshopRow.objects.create(
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop_name="京东旗舰店",
            snapshot_date="2026-12-24",
            source_row_key="acl-test-row-1",
            sku_id="88001001",
            product_code="ERP-ACL-001",
            raw_json={"SKU商家编码": "ERP-ACL-001"},
            source_row_number=1,
            last_import_batch_id=ns_batch.id,
        )
        NetshopRow.objects.create(
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop_name="京东旗舰店",
            snapshot_date="2026-12-24",
            source_row_key="acl-test-row-2",
            sku_id="88001002",
            product_code="ERP-ACL-COMBO",
            raw_json={"SKU商家编码": "ERP-ACL-COMBO"},
            source_row_number=2,
            last_import_batch_id=ns_batch.id,
        )

        # Verify migration 0007 + 0008 allow teruisi_netshop_reader to pass
        # both column-privilege checks AND RLS on sales_data_revisions (only 'erp' visible, not 'sales').
        SalesDataRevision.objects.update_or_create(
            domain="sales", defaults={"revision": 9, "source_digest": "c" * 64}
        )
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'teruisi_netshop_reader'")
                if cur.fetchone() is not None:
                    cur.execute("ALTER TABLE public.sales_data_revisions ENABLE ROW LEVEL SECURITY")
                    cur.execute("SET LOCAL ROLE teruisi_netshop_reader")
                    validate_jd_sku_erp_lookup_read(cur)
                    cur.execute("SELECT domain FROM public.sales_data_revisions ORDER BY domain")
                    visible_domains = [row[0] for row in cur.fetchall()]
                    self.assertEqual(visible_domains, ["erp"])
                    cur.execute("RESET ROLE")
                    cur.execute("ALTER TABLE public.sales_data_revisions DISABLE ROW LEVEL SECURITY")

        role = "teruisi_netshop_reader_acl_test"
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(f"DROP ROLE IF EXISTS {role}")
                cur.execute(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE")
                cur.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
                cur.execute(
                    f"GRANT SELECT ON netshop_data_revisions, netshop_import_batches, netshop_rows TO {role}"
                )
                grant_jd_sku_erp_lookup_read(cur, role=role)
                cur.execute(f"SET LOCAL ROLE {role}")
                validate_jd_sku_erp_lookup_read(cur)

            payload = read_jd_sku_erp_lookup(validate_lookup_query(["88001001", "88001002"], None))
            by_sku = {row["skuId"]: row for row in payload["results"]}
            self.assertEqual(by_sku["88001001"]["status"], "goods")
            self.assertEqual(by_sku["88001001"]["erpProductCode"], "ERP-ACL-001")
            self.assertEqual(by_sku["88001002"]["status"], "combo")
            self.assertEqual(by_sku["88001002"]["children"][0]["quantity"], 2.0)

            with connection.cursor() as cur:
                cur.execute("RESET ROLE")
                cur.execute(f"REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {role}")
                cur.execute(f"REVOKE USAGE ON SCHEMA public FROM {role}")
                cur.execute(f"DROP ROLE {role}")
