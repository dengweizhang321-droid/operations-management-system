from __future__ import annotations

from datetime import timedelta
import importlib
from unittest.mock import MagicMock, patch
import uuid

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from erp_reference.models import ErpComboItem
from inventory import guangdong as gd
from inventory import guangdong_self_operated as so
from inventory.jd_logistics_models import JdLogisticsBatch, JdLogisticsDepartment, JdLogisticsFact
from inventory.jd_sku_mapping import DATASET, SOURCE, jd_sku_erp_codes
from inventory.jd_sku_mapping_permissions import (NETSHOP_BATCH_COLUMNS, NETSHOP_ROW_COLUMNS,
                                                  validate_jd_sku_mapping_read)
from inventory.models import GuangdongMonitorItem
from netshop.models import NetshopImportBatch, NetshopRow
from sales.auth import Principal
from teruisi_backend import health

migration = importlib.import_module("inventory.migrations.0019_jd_sku_mapping_reader_grants")
EMPTY_SALES = {"asOfDate": None, "dataStartDate": None, "truncated": False, "rows": []}


def shop_goods(rows, *, batch_id="map-1", snapshot="2026-12-23", row_count=None):
    NetshopImportBatch.objects.create(
        id=batch_id, source=SOURCE, dataset=DATASET, platform="吉客云", shop_name="吉客云网店商品", file_name="x",
        file_size_bytes=1, file_hash=batch_id, raw_file_hash=batch_id, content_hash=batch_id, scope_key=batch_id,
        status="completed", row_count=len(rows) if row_count is None else row_count, snapshot_date=snapshot,
        created_at=snapshot, completed_at=snapshot)
    for index, row in enumerate(rows):
        key = f"{batch_id}-{index}"
        NetshopRow.objects.create(**{
            "source_row_key": key, "source_row_hash": key, "first_import_batch_id": batch_id,
            "last_import_batch_id": batch_id, "source_row_number": index, "source": SOURCE, "dataset": DATASET,
            "platform": "吉客云", "shop_name": "吉客云网店商品", "warehouse_type": "京东", **row})


class JdSkuMappingTests(TestCase):
    def test_exact_ids_from_the_latest_complete_snapshot_only(self):
        shop_goods([{"spu_id": "1", "product_code": "OLD"}, {"spu_id": "9", "product_code": "OLD-9"}],
                   batch_id="map-0", snapshot="2026-12-22")
        shop_goods([
            {"spu_id": "1", "product_code": "A"}, {"spu_id": "1", "product_code": "A"},
            {"spu_id": "2", "product_code": ""},
            {"spu_id": "3", "product_code": "X"}, {"spu_id": "3", "product_code": "Y"},
            {"spu_id": "4", "product_code": "T", "warehouse_type": "天猫"},
            {"spu_id": "5", "product_code": "SPU"}, {"spu_id": "77", "sku_id": "5", "product_code": "SKU"},
        ])
        self.assertEqual(jd_sku_erp_codes(["1", "2", "3", "4", "5", "9", ""]), ("2026-12-23", {"1": "A", "5": "SKU"}))

    def test_missing_or_incomplete_snapshot_maps_nothing(self):
        self.assertEqual(jd_sku_erp_codes(["1"]), (None, {}))
        shop_goods([{"spu_id": "1", "product_code": "A"}], row_count=2)
        self.assertEqual(jd_sku_erp_codes(["1"]), (None, {}))

    def test_queries_name_only_granted_columns(self):
        shop_goods([{"spu_id": "1", "product_code": "A"}])
        with self.assertNumQueries(4) as captured:
            jd_sku_erp_codes(["1"])
        allowed = {"netshop_rows": set(NETSHOP_ROW_COLUMNS), "netshop_import_batches": set(NETSHOP_BATCH_COLUMNS)}
        import re
        for query in captured.captured_queries:
            for table, column in re.findall(r'"(netshop_\w+)"\."(\w+)"', query["sql"]):
                self.assertIn(column, allowed[table], query["sql"])


class SelfOperatedColumnsTests(TestCase):
    def setUp(self):
        self.principal = Principal(email="gd-test@example.invalid", display_name="Test", role="admin", scope=None)
        self.day = timezone.localdate() - timedelta(days=1)
        self.department = JdLogisticsDepartment.objects.create(id="jd-selfop-test", name="供应商", business_unit_code="jd-selfop-test", updated_by="t")
        for code in ("GD-1", "GD-2", "GD-3"):
            GuangdongMonitorItem.objects.create(product_code=code, updated_by="t")

    def facts(self, day, rows, *, department=None, kind="self_operated"):
        department = department or self.department
        batch = JdLogisticsBatch.objects.create(
            department=department, source_kind=kind, range_start=day, range_end=day + timedelta(days=1),
            raw_file_hash="a" * 64, content_hash="b" * 64, file_name="x", row_count=len(rows), status="imported",
            scope_revision=1, origin="manual", actor="t")
        for index, (sku, warehouse, values) in enumerate(rows):
            data = {"goodsCode": sku, "goodsName": "商品" + sku, "availableQuantity": None, "purchaseInTransitQuantity": None,
                    "outbound7dQuantity": None, "outbound14dQuantity": None, "outbound30dQuantity": None, **values}
            JdLogisticsFact.objects.create(department=department, batch=batch, source_kind=kind, business_date=day,
                                           goods_code=sku, row_hash=uuid.uuid4().hex, occurrence=index + 1, data=data)

    def monitor(self, **options):
        with patch.object(gd, "_sales_query", return_value=EMPTY_SALES):
            return gd.monitor(self.principal, options)

    def test_latest_day_is_summed_mapped_and_kept_out_of_the_totals(self):
        self.facts(self.day - timedelta(days=1), [("1", "广州", {"availableQuantity": 900})])
        self.facts(self.day, [
            ("1", "广州", {"availableQuantity": 10, "purchaseInTransitQuantity": 5, "outbound7dQuantity": 1, "outbound14dQuantity": 2, "outbound30dQuantity": 4}),
            ("1", "北京", {"availableQuantity": 7, "outbound7dQuantity": 0, "outbound30dQuantity": 6}),
            ("2", "广州", {"availableQuantity": 3}),
            ("3", "广州", {"availableQuantity": 9, "outbound30dQuantity": 1}),
            ("4", "广州", {"availableQuantity": 1, "outbound30dQuantity": 12}),
            ("5", "广州", {"availableQuantity": 50}),
        ])
        pop = JdLogisticsDepartment.objects.create(id="jd-pop", name="POP", business_unit_code="pop", updated_by="t")
        self.facts(self.day, [("1", "广州", {"availableQuantity": 1000})], department=pop, kind="inventory")
        shop_goods([{"spu_id": "1", "product_code": "GD-1"}, {"spu_id": "2", "product_code": "GD-1"},
                    {"spu_id": "3", "product_code": "TC-1"}, {"spu_id": "4", "product_code": ""},
                    {"spu_id": "5", "product_code": "NOT-WATCHED"}])
        for child, milli in (("GD-2", 2000), ("GD-3", 1500), ("PART", 1000)):
            ErpComboItem.objects.create(parent_code="TC-1", parent_name="组合", child_code=child, child_name=child,
                                        child_quantity_milli=milli, source_row_number=1, last_import_batch_id="t", created_at=timezone.now(), updated_at=timezone.now())
        result = self.monitor()
        items = {row["productCode"]: row for row in result["items"]}
        values = lambda code: [items[code][field] for field in so.METRICS]
        self.assertEqual(values("GD-1"), [20, 5, 1, 2, 10])
        self.assertEqual(items["GD-1"]["selfOperatedSkus"], ["1", "2"])
        self.assertEqual(values("GD-2"), [18, None, None, None, 2])
        # 组合数量不是整数时不折算；没有对应商品保持未知，不写 0。
        self.assertEqual(values("GD-3"), [None] * 5)
        self.assertEqual(items["GD-3"]["selfOperatedSkus"], [])
        summary = result["selfOperated"]
        self.assertEqual((summary["businessDate"], summary["mappingDate"]), (self.day.isoformat(), "2026-12-23"))
        self.assertEqual((summary["skuCount"], summary["linkedSkuCount"], summary["unmatchedSkuCount"]), (5, 3, 1))
        self.assertEqual([row["goodsCode"] for row in summary["unmatchedSkus"]], ["4"])
        self.assertTrue(all(row["allStockQuantity"] is None for row in result["items"]))
        self.assertTrue(any("京东自营仅展示" in text for text in result["disclosures"]))
        self.assertLessEqual(len(result["disclosures"]), 15)

    def test_without_report_or_mapping_the_page_still_reads(self):
        result = self.monitor()
        self.assertIsNone(result["selfOperated"]["businessDate"])
        self.assertTrue(all(row["selfOperatedStockQuantity"] is None for row in result["items"]))
        self.facts(self.day, [("1", "广州", {"availableQuantity": 1})])
        summary = self.monitor()["selfOperated"]
        self.assertEqual((summary["mappingDate"], summary["unmatchedSkuCount"]), (None, 1))

    def test_shared_projection_used_by_bi_does_not_read_jd_or_netshop(self):
        self.facts(self.day, [("1", "广州", {"availableQuantity": 1})])
        with patch.object(gd, "_sales_query", return_value=EMPTY_SALES), patch.object(gd, "attach_self_operated", side_effect=AssertionError):
            self.assertEqual(set(gd.overview_risks(self.principal, ["GD-1"])), {"GD-1"})


class ReaderGrantTests(SimpleTestCase):
    def test_migration_and_readiness_use_the_same_columns(self):
        self.assertEqual(migration.GRANTS, (("netshop_rows", NETSHOP_ROW_COLUMNS), ("netshop_import_batches", NETSHOP_BATCH_COLUMNS)))
        cursor = MagicMock()
        cursor.fetchone.return_value = (True,)
        validate_jd_sku_mapping_read(cursor)
        cursor.fetchone.return_value = (False,)
        with self.assertRaises(ValueError):
            validate_jd_sku_mapping_read(cursor)

    def test_only_the_inventory_reader_requires_the_columns(self):
        postgres = MagicMock(vendor="postgresql")
        postgres.introspection.table_names.return_value = []
        cursor = MagicMock()
        cursor.fetchone.return_value = (False,)
        with patch.object(health, "connection", postgres):
            for options, code in (({"writer": False}, "inventory_reader_jd_sku_mapping_columns_missing"),
                                  ({"writer": True}, "inventory_writer_schema_missing"),
                                  ({"writer": False, "bi_consumer": True}, "inventory_reader_schema_missing")):
                with self.subTest(options=options), self.assertRaises(health.ReadinessError) as raised:
                    health._validate_inventory_schema(cursor, **options)
                self.assertEqual(raised.exception.code, code)
