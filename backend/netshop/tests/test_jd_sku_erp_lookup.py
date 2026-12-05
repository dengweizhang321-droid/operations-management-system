"""Exact SKU商家编码 -> ERP goods/combo lookup: no fuzzy matching, no guesses."""
from __future__ import annotations

import hashlib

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

    def master_batch(self, *, shop="京东旗舰店", snapshot="2026-11-01", status="completed"):
        self.batch_counter += 1
        batch_id = f"master-batch-{self.batch_counter}"
        NetshopImportBatch.objects.create(
            id=batch_id, source="jd_product_master", dataset="product_master", platform="京东",
            shop_name=shop, file_name="master.xlsx", file_size_bytes=1,
            file_hash=f"{self.batch_counter:064x}", raw_file_hash="f" * 64, content_hash="1" * 64,
            scope_key="2" * 64, status=status, row_count=1, snapshot_date=snapshot,
            created_at=timezone.now().isoformat(), completed_at=timezone.now().isoformat(),
        )
        return batch_id

    def master_row(self, *, sku_id, shop="京东旗舰店", batch_id=None, merchant_code="ERP-001", snapshot="2026-11-01", raw_extra=None):
        batch_id = batch_id or self.master_batch(shop=shop, snapshot=snapshot)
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

    def test_sku_not_in_master(self):
        result = self.lookup(["7007007"])
        row = result["results"][0]
        self.assertEqual(row["status"], "sku_not_in_master")
        self.assertIsNone(row["masterSnapshot"])

    def test_sku_not_in_master_when_only_stale_batch_exists(self):
        stale_batch = self.master_batch(shop="京东旗舰店", snapshot="2026-01-01")
        self.master_row(sku_id="7007008", shop="京东旗舰店", batch_id=stale_batch, merchant_code="X", snapshot="2026-01-01")
        # Newer completed batch for the same shop supersedes the stale one;
        # the stale row's SKU must not resolve as current.
        self.master_batch(shop="京东旗舰店", snapshot="2026-11-01")
        result = self.lookup(["7007008"])
        self.assertEqual(result["results"][0]["status"], "sku_not_in_master")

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
