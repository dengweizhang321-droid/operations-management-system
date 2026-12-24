from datetime import date, timedelta
import json
import uuid
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase, TestCase, RequestFactory
from django.utils import timezone

from inventory import guangdong as gd
from inventory import guangdong_views as views
from inventory.models import GuangdongMonitorItem, GuangdongSupplierCycle, GuangdongMonitorAudit, InventoryAgeLine, InventoryWriteAuthority, InventoryImportBatch, InventoryStockLine, ReplenishmentPlanItem
from inventory.errors import InventoryApiError
from sales.models import ErpProductMaster
from sales.auth import Principal
from sales.tests.factories import signed_headers, TEST_SECRET, make_line
from sales.models import SalesOrderLine


class RiskTests(SimpleTestCase):
    def fields(self, **updates):
        args = dict(available=100, sales30=300, lead=10, buffer=7, snapshot=date(2026, 9, 8))
        args.update(updates)
        return gd.risk_fields(**args)

    def test_inclusive_thresholds_and_order_date(self):
        with patch.object(gd.timezone, "localdate", return_value=date(2026, 9, 9)):
            self.assertEqual(self.fields()["risk"], "urgent")
            self.assertEqual(self.fields(available=169)["risk"], "warning")
            self.assertEqual(self.fields(available=170)["risk"], "healthy")
            self.assertEqual(self.fields(available=171)["risk"], "healthy")
            self.assertEqual(self.fields(available=170)["latestOrderDate"], "2026-09-09")
            self.assertEqual(self.fields(available=100)["latestOrderDate"], "2026-09-09")
            self.assertEqual(self.fields(available=270)["latestOrderDate"], "2026-09-18")

    def test_missing_is_not_zero_and_all_risk_reasons_remain(self):
        self.assertEqual(self.fields(available=None)["risk"], "unknown")
        self.assertEqual(self.fields(available=0)["risk"], "no_stock")
        self.assertEqual(self.fields(available=-5)["risk"], "no_stock")
        result = self.fields(available=1801, lead=200)
        self.assertEqual(result["risk"], "stale")
        self.assertIn("库存周转大于180天", result["riskReasons"])
        self.assertIn("销售周转不超过生产周期", result["riskReasons"])

    def test_missing_cycle_zero_sales_and_unmatched_sales(self):
        self.assertEqual(self.fields(lead=None)["risk"], "unknown")
        self.assertEqual(self.fields(sales30=None)["risk"], "unknown")
        self.assertEqual(self.fields(sales30=0)["risk"], "unknown")
        self.assertEqual(self.fields(available=1800)["risk"], "healthy")
        self.assertEqual(self.fields(available=1801)["risk"], "stale")


class GuangdongTests(TestCase):
    def setUp(self):
        InventoryWriteAuthority.objects.filter(id=1).update(status="postgres", authority_epoch=uuid.uuid4(), cutover_id="gd-test", migration_verify_run_id="gd-test-verify", activated_at=timezone.now())
        self.principal = Principal(email="gd-test@example.invalid", display_name="Test", role="admin", scope=None)
        self.today = timezone.localdate()
        for code in ["00123", "B", "MISSING"]:
            ErpProductMaster.objects.create(product_code=code, product_name="测试产品" + code, specification="型号" + code, supplier="供应商甲", source_row_number=1, last_import_batch_id="test", created_at="", updated_at="")

    def save_rows(self, rows):
        preview = gd.preview(rows)
        return gd.mutate({"action": "import", "rows": rows, "version": preview["version"], "contentHash": preview["contentHash"], "source": "test"}, self.principal.email)

    def batch(self):
        batch = InventoryImportBatch.objects.create(id="gd-stock", dataset="stock", source="test", file_name="test.xlsx", file_size_bytes=1, file_hash="a" * 64, raw_file_hash="b" * 64, content_hash="c" * 64, scope_key="test", sheet_name="test", snapshot_date=self.today, status="completed", completed_at=timezone.now())
        for code, warehouse, quantity in [("00123", "广东仓", 100), ("00123", "广东仓-欧洲站", 999), ("00123", "京东仓", 999), ("B", "广东仓", 0)]:
            InventoryStockLine.objects.create(batch_id=batch.id, row_key=code + warehouse, source_row_number=1, snapshot_date=self.today, warehouse=warehouse, product_code=code, available_quantity=quantity, in_transit_quantity=1000, unit_cost_cents=500, inventory_age_days=10)
        return batch

    def sales(self, **updates):
        result = {"asOfDate": self.today.isoformat(), "dataStartDate": (self.today - timedelta(days=120)).isoformat(), "truncated": False, "rows": [
            {"productCode": "00123", "warehouseKey": gd._warehouse_key("广东仓"), "sales7dQuantity": 70, "sales15dQuantity": 150, "sales30dQuantity": 300, "sales90dQuantity": 900},
            {"productCode": "00123", "warehouseKey": gd._warehouse_key("广东仓-欧洲站"), "sales7dQuantity": 7000, "sales15dQuantity": 15000, "sales30dQuantity": 30000, "sales90dQuantity": 90000},
        ]}
        result.update(updates)
        return result

    CHANNEL_STOCK = [("上海公共平台仓28号库-京东", 40), ("北京公共平台仓23号库-京东", 15), ("ZA菜鸟华南佛山三水标准仓", 25), ("刷刷仓", 500)]

    def add_channel_stock(self):
        for warehouse, quantity in self.CHANNEL_STOCK:
            InventoryStockLine.objects.create(batch_id="gd-stock", row_key="00123" + warehouse, source_row_number=1, snapshot_date=self.today, warehouse=warehouse, product_code="00123", available_quantity=quantity)

    def channel_sales(self):
        base = self.sales()
        extra = [
            {"productCode": "00123", "warehouseKey": gd._warehouse_key("京东仓"), "sales7dQuantity": 1, "sales15dQuantity": 3, "sales30dQuantity": 5},
            {"productCode": "00123", "warehouseKey": gd._warehouse_key("上海公共平台仓28号库-京东"), "sales7dQuantity": 2, "sales15dQuantity": 4, "sales30dQuantity": 6},
            {"productCode": "00123", "warehouseKey": gd._warehouse_key("北京公共平台仓23号库-京东"), "sales7dQuantity": 4, "sales15dQuantity": 8, "sales30dQuantity": 16},
            {"productCode": "00123", "warehouseKey": gd._warehouse_key("ZA菜鸟华南佛山三水标准仓"), "sales7dQuantity": 5, "sales15dQuantity": 10, "sales30dQuantity": 20},
            {"productCode": "00123", "warehouseKey": gd._warehouse_key("刷刷仓"), "sales7dQuantity": 100, "sales15dQuantity": 200, "sales30dQuantity": 300},
            {"productCode": "00123", "warehouseKey": gd._warehouse_key("未知测试仓XYZ"), "sales7dQuantity": 1000, "sales15dQuantity": 2000, "sales30dQuantity": 3000},
        ]
        return self.sales(rows=base["rows"] + extra)

    def test_tmall_and_jd_totals_and_sales_are_display_only(self):
        self.save_rows([{"productCode": "00123"}, {"productCode": "B"}])
        self.batch()
        GuangdongSupplierCycle.objects.create(supplier="供应商甲", lead_days=10, updated_by="test")
        with patch.object(gd, "_sales_query", return_value=self.sales()):
            plain = {row["productCode"]: row for row in gd.monitor(self.principal, {})["items"]}
        # fixture rows: 京东仓 999 (regex-inferred jd) and 广东仓-欧洲站 999 (guangdong) already exist
        self.assertEqual((plain["00123"]["jdStockQuantity"], plain["00123"]["tmallStockQuantity"]), (999, 0))
        self.add_channel_stock()
        with patch.object(gd, "_sales_query", return_value=self.channel_sales()):
            result = gd.monitor(self.principal, {})
        items = {row["productCode"]: row for row in result["items"]}
        item = items["00123"]
        # jd stock: 999 + 40 + 15 = 1054; tmall: 25; 刷刷仓 500 and 欧洲站 999 excluded
        self.assertEqual((item["jdStockQuantity"], item["tmallStockQuantity"]), (1054, 25))
        # jd sales: 7d 1+2+4=7, 15d 3+4+8=15, 30d 5+6+16=27; tmall: 5/10/20; unknown and 刷刷仓 keys ignored
        self.assertEqual((item["jdOutbound7dQuantity"], item["jdOutbound15dQuantity"], item["jdOutbound30dQuantity"]), (7, 15, 27))
        self.assertEqual((item["tmallOutbound7dQuantity"], item["tmallOutbound15dQuantity"], item["tmallOutbound30dQuantity"]), (5, 10, 20))
        # product with only a 广东仓 row has no jd/tmall rows: stock 0, sales 0 (covered window)
        other = items["B"]
        self.assertEqual((other["jdStockQuantity"], other["tmallStockQuantity"]), (0, 0))
        self.assertEqual((other["jdOutbound30dQuantity"], other["tmallOutbound7dQuantity"]), (0, 0))
        # 广东仓 fields are untouched by the extra rows
        for key in ("risk", "riskReasons", "turnoverDays", "latestOrderDate", "availableQuantity", "outbound7dQuantity", "outbound15dQuantity", "outbound30dQuantity", "inTransitQuantity"):
            self.assertEqual(item[key], plain["00123"][key], key)
        self.assertEqual((item["risk"], item["turnoverDays"], item["outbound30dQuantity"]), ("urgent", 10, 300))
        self.assertTrue(any("天猫仓" in text and "仅展示" in text for text in result["disclosures"]))

    def test_channel_sales_none_when_coverage_short_but_stock_remains(self):
        self.save_rows([{"productCode": "00123"}])
        self.batch(); self.add_channel_stock()
        # start = today - 10 days: 7d covered, 15d and 30d not
        with patch.object(gd, "_sales_query", return_value=self.channel_sales() | {"dataStartDate": (self.today - timedelta(days=10)).isoformat()}):
            item = gd.monitor(self.principal, {})["items"][0]
        self.assertEqual((item["jdOutbound7dQuantity"], item["jdOutbound15dQuantity"], item["jdOutbound30dQuantity"]), (7, None, None))
        self.assertEqual((item["tmallOutbound7dQuantity"], item["tmallOutbound15dQuantity"], item["tmallOutbound30dQuantity"]), (5, None, None))
        with patch.object(gd, "_sales_query", return_value=self.channel_sales() | {"dataStartDate": self.today.isoformat()}):
            item = gd.monitor(self.principal, {})["items"][0]
        self.assertEqual((item["jdStockQuantity"], item["tmallStockQuantity"]), (1054, 25))
        for key in ("jdOutbound7dQuantity", "jdOutbound15dQuantity", "jdOutbound30dQuantity", "tmallOutbound7dQuantity", "tmallOutbound15dQuantity", "tmallOutbound30dQuantity"):
            self.assertIsNone(item[key], key)

    def test_all_warehouse_outbound_summary_excludes_shuashua_and_is_display_only(self):
        self.save_rows([{"productCode": "00123"}, {"productCode": "B"}])
        self.batch(); self.add_channel_stock()
        GuangdongSupplierCycle.objects.create(supplier="供应商甲", lead_days=10, updated_by="test")
        with patch.object(gd, "_sales_query", return_value=self.sales()):
            plain = {row["productCode"]: row for row in gd.monitor(self.principal, {})["items"]}
        with patch.object(gd, "_sales_query", return_value=self.channel_sales()):
            result = gd.monitor(self.principal, {})
        items = {row["productCode"]: row for row in result["items"]}
        item = items["00123"]
        # 广东仓 70 + 欧洲站 7000 + 京东仓 1 + 京东28号库 2 + 京东23号库 4 + 菜鸟 5 + 未知仓 1000; 刷刷仓 100 excluded
        self.assertEqual((item["allOutbound7dQuantity"], item["allOutbound15dQuantity"], item["allOutbound30dQuantity"]), (8082, 17175, 33347))
        # no sales rows at all for B but window covered: 0, not None
        self.assertEqual((items["B"]["allOutbound7dQuantity"], items["B"]["allOutbound15dQuantity"], items["B"]["allOutbound30dQuantity"]), (0, 0, 0))
        # display only: risk and every 广东仓 field are identical to the run without the extra rows
        for key in ("risk", "riskReasons", "turnoverDays", "latestOrderDate", "outbound7dQuantity", "outbound15dQuantity", "outbound30dQuantity"):
            self.assertEqual(item[key], plain["00123"][key], key)
        self.assertEqual((item["risk"], item["turnoverDays"]), ("urgent", 10))
        self.assertTrue(any("销量汇总" in text and "不含刷刷仓" in text for text in result["disclosures"]))
        # stock/in-transit summary: 广东仓 100 + 欧洲站 999 + 京东仓 999 + 40 + 15 + 25 = 2178; 刷刷仓 500 excluded
        self.assertEqual((item["allStockQuantity"], item["allInTransitQuantity"]), (2178, 3000))
        self.assertEqual((items["B"]["allStockQuantity"], items["B"]["allInTransitQuantity"]), (0, 1000))
        self.assertTrue(any("库存 / 在途汇总" in text and "含广东仓" in text and "刷刷仓" in text for text in result["disclosures"]))
        # 不计入库存的仓库（代发仓，includeInInventory=false）有库存也不计入
        InventoryStockLine.objects.create(batch_id="gd-stock", row_key="00123代发测试仓", source_row_number=1, snapshot_date=self.today, warehouse="某代发测试仓", warehouse_category="dropship", include_in_inventory=False, product_code="00123", available_quantity=777, in_transit_quantity=333)
        with patch.object(gd, "_sales_query", return_value=self.channel_sales()):
            excluded = {row["productCode"]: row for row in gd.monitor(self.principal, {})["items"]}
        self.assertEqual((excluded["00123"]["allStockQuantity"], excluded["00123"]["allInTransitQuantity"]), (2178, 3000))
        # start = today - 10 days: 7d covered, 15d and 30d not
        with patch.object(gd, "_sales_query", return_value=self.channel_sales() | {"dataStartDate": (self.today - timedelta(days=10)).isoformat()}):
            short = {row["productCode"]: row for row in gd.monitor(self.principal, {})["items"]}
        self.assertEqual((short["00123"]["allOutbound7dQuantity"], short["00123"]["allOutbound15dQuantity"], short["00123"]["allOutbound30dQuantity"]), (8082, None, None))
        self.assertEqual((short["B"]["allOutbound7dQuantity"], short["B"]["allOutbound15dQuantity"], short["B"]["allOutbound30dQuantity"]), (0, None, None))

    def test_channel_fields_none_without_stock_batch(self):
        self.save_rows([{"productCode": "00123"}])
        with patch.object(gd, "_sales_query", return_value=self.channel_sales()):
            item = gd.monitor(self.principal, {})["items"][0]
        self.assertIsNone(item["jdStockQuantity"])
        self.assertIsNone(item["tmallStockQuantity"])
        self.assertIsNone(item["allStockQuantity"])
        self.assertIsNone(item["allInTransitQuantity"])
        # literal "京东仓" key is neither in the mapping nor in any stock row here, so it is ignored: jd 6+16=22
        self.assertEqual((item["jdOutbound30dQuantity"], item["tmallOutbound30dQuantity"]), (22, 20))

    def test_monitor_source_snapshot_includes_erp_revision_without_changing_risk_rules(self):
        from sales.models import SalesDataRevision
        self.save_rows([{"productCode": "00123"}])
        self.batch()
        SalesDataRevision.objects.update_or_create(domain="erp", defaults={"revision": 1})
        with patch.object(gd, "_sales_query", return_value=self.sales()):
            before = gd.monitor(self.principal, {})
            SalesDataRevision.objects.filter(domain="erp").update(revision=2)
            after = gd.monitor(self.principal, {})
        self.assertNotEqual(before["version"], after["version"])
        self.assertNotEqual(before["sourceSnapshot"], after["sourceSnapshot"])
        self.assertEqual(before["distribution"], after["distribution"])

    def age_batch(self, age=45):
        batch = InventoryImportBatch.objects.create(id="gd-age", dataset="age", source="test", file_name="age.xlsx", file_size_bytes=1, file_hash="d" * 64, raw_file_hash="e" * 64, content_hash="f" * 64, scope_key="age", sheet_name="test", snapshot_date=self.today - timedelta(days=1), status="completed", completed_at=timezone.now())
        InventoryAgeLine.objects.create(batch_id=batch.id, row_key="00123广东仓", source_row_number=1, snapshot_date=batch.snapshot_date, warehouse="广东仓", product_code="00123", inventory_age_days=age)
        InventoryAgeLine.objects.create(batch_id=batch.id, row_key="00123广东仓-欧洲站", source_row_number=2, snapshot_date=batch.snapshot_date, warehouse="广东仓-欧洲站", product_code="00123", inventory_age_days=999)
        return batch

    def test_import_preview_atomic_errors_and_leading_zero(self):
        self.save_rows([{"productCode": "00123", "active": True, "notes": "首条"}])
        bad = gd.preview([{"productCode": "B"}, {"productCode": "unknown"}])
        self.assertFalse(bad["valid"])
        with self.assertRaises(InventoryApiError):
            gd.mutate({"action": "import", "rows": [{"productCode": "B"}, {"productCode": "unknown"}], "version": bad["version"], "contentHash": bad["contentHash"]}, self.principal.email)
        self.assertFalse(GuangdongMonitorItem.objects.filter(product_code="B").exists())
        self.assertTrue(GuangdongMonitorItem.objects.filter(product_code="00123").exists())
        self.assertEqual(GuangdongMonitorAudit.objects.filter(status="rejected").count(), 1)
        self.assertFalse(gd.preview([{"productCode": 123}])["valid"])
        self.assertFalse(gd.preview([{"productCode": "B", "active": True}, {"productCode": "B", "active": False}])["valid"])

    def test_semantic_idempotency_and_concurrent_pause(self):
        rows = [{"productCode": "00123", "notes": "a"}, {"productCode": "B"}]
        old = gd.preview(rows)
        self.save_rows(rows)
        revision = gd.version()
        self.assertEqual(self.save_rows(list(reversed(rows)))["status"], "unchanged")
        self.assertEqual(revision, gd.version())
        self.save_rows([{"productCode": "00123", "active": False, "notes": "a"}])
        with self.assertRaises(InventoryApiError) as caught:
            gd.mutate({"action": "import", "rows": rows, "version": old["version"], "contentHash": old["contentHash"]}, self.principal.email)
        self.assertEqual(caught.exception.status, 409)
        self.assertFalse(GuangdongMonitorItem.objects.get(product_code="00123").active)
        self.assertTrue(GuangdongMonitorItem.objects.get(product_code="B").active)

    def test_cycles_validation_and_supplier_change(self):
        self.save_rows([{"productCode": "00123"}])
        for lead, buffer in [(0, 7), (366, 7), (True, 7), (5, -1), (5, 366)]:
            with self.assertRaises(InventoryApiError):
                gd.mutate({"action": "supplier", "supplier": "供应商甲", "leadDays": lead, "bufferDays": buffer, "version": gd.version()}, self.principal.email)
        gd.mutate({"action": "supplier", "supplier": "供应商甲", "leadDays": 10, "version": gd.version()}, self.principal.email)
        self.assertEqual(GuangdongSupplierCycle.objects.get(supplier="供应商甲").buffer_days, 7)
        self.batch()
        InventoryStockLine.objects.filter(warehouse="广东仓", product_code="00123").update(supplier="供应商乙")
        with patch.object(gd, "_sales_query", return_value=self.sales()):
            item = gd.monitor(self.principal, {})["items"][0]
        self.assertEqual(item["supplier"], "供应商乙")
        self.assertIsNone(item["leadDays"])

    def test_exact_warehouse_distribution_export_and_in_transit(self):
        self.save_rows([{"productCode": code} for code in ["00123", "B", "MISSING"]])
        self.batch()
        self.age_batch()
        GuangdongSupplierCycle.objects.create(supplier="供应商甲", lead_days=10, updated_by="test")
        ReplenishmentPlanItem.objects.create(id="gd-plan", source_batch_id="gd-stock", product_code="00123", product_name="测试产品00123", warehouse="广东仓", order_date=self.today - timedelta(days=2), suggested_quantity=40, planned_quantity=35, operator_name="运营甲", buyer="采购甲")
        with patch.object(gd, "_sales_query", return_value=self.sales()):
            result = gd.monitor(self.principal, {"pageSize": 1})
            self.assertEqual(result["metrics"]["availableQuantity"], 100)
            self.assertEqual(result["metrics"]["missingStockCount"], 1)
            self.assertEqual(sum(row["itemCount"] for row in result["distribution"]), 3)
            self.assertEqual(sum(row["quantity"] for row in result["distribution"]), 100)
            full = gd.monitor(self.principal, {"version": result["version"], "pageSize": 1}, export=True)
            self.assertEqual(len(full["items"]), 3)
            item = next(row for row in full["items"] if row["productCode"] == "00123")
            self.assertEqual(item["risk"], "urgent")
            self.assertEqual(item["turnoverDays"], 10)
            self.assertEqual(item["inTransitQuantity"], 1000)
            self.assertEqual(item["outbound15dQuantity"], 150)
            self.assertEqual(item["inventoryAgeDays"], 45)
            self.assertEqual(item["replenishmentQuantity"], 35)
            self.assertEqual(item["latestReplenishmentOrderDate"], (self.today - timedelta(days=2)).isoformat())
            self.assertEqual(item["operatorName"], "运营甲")
            self.assertEqual(item["buyer"], "采购甲")
            self.assertIsNone(item["leadDaysOverride"])
            self.assertEqual(item["cycleSource"], "供应商设置")
            self.assertEqual(item["operatorNameSource"], "最新备货计划")
            self.assertEqual(item["buyerSource"], "最新备货计划")
            self.assertEqual(full["sync"]["inventoryAgeAsOf"], (self.today - timedelta(days=1)).isoformat())
            with self.assertRaises(InventoryApiError): gd.monitor(self.principal, {"version": "old"}, export=True)

    def test_item_overrides_and_default_sources(self):
        self.save_rows([{"productCode": "00123"}]); self.batch()
        GuangdongSupplierCycle.objects.create(supplier="供应商甲", lead_days=12, buffer_days=8, updated_by="test")
        ReplenishmentPlanItem.objects.create(id="gd-plan-defaults", source_batch_id="gd-stock", product_code="00123", product_name="测试产品00123", warehouse="广东仓", order_date=self.today, suggested_quantity=20, planned_quantity=20, operator_name="运营默认", buyer="采购默认")
        with patch.object(gd, "_sales_query", return_value=self.sales()):
            initial = gd.monitor(self.principal, {})["items"][0]
        self.assertEqual((initial["leadDays"], initial["bufferDays"], initial["cycleSource"]), (12, 8, "供应商设置"))
        self.assertEqual((initial["supplierLeadDays"], initial["supplierBufferDays"]), (12, 8))
        self.assertEqual((initial["operatorName"], initial["operatorNameSource"]), ("运营默认", "最新备货计划"))
        self.assertEqual((initial["planOperatorName"], initial["planBuyer"]), ("运营默认", "采购默认"))

        before_version = gd.version()
        payload = {"action": "item", "productCode": "00123", "leadDays": 20, "bufferDays": 5, "operatorName": "运营覆盖", "buyer": "采购覆盖", "risk": "healthy", "riskReason": "已核实现货可持续供应", "version": before_version}
        self.assertEqual(gd.mutate(payload, self.principal.email)["status"], "saved")
        self.assertEqual(gd.mutate(payload, self.principal.email)["status"], "unchanged")
        with patch.object(gd, "_sales_query", return_value=self.sales()):
            overridden = gd.monitor(self.principal, {})["items"][0]
        self.assertEqual((overridden["leadDays"], overridden["bufferDays"], overridden["cycleSource"]), (20, 5, "型号设置"))
        self.assertEqual((overridden["operatorName"], overridden["operatorNameSource"]), ("运营覆盖", "型号设置"))
        self.assertEqual((overridden["buyer"], overridden["buyerSource"]), ("采购覆盖", "型号设置"))
        self.assertEqual((overridden["risk"], overridden["riskSource"]), ("healthy", "型号设置"))
        self.assertEqual(overridden["autoRisk"], "urgent")
        self.assertIn("人工设置：已核实现货可持续供应", overridden["riskReasons"])
        self.assertIn("系统原判：紧急补货", overridden["riskReasons"][1])

        with self.assertRaises(InventoryApiError):
            gd.mutate({**payload, "leadDays": None, "bufferDays": 5, "version": gd.version()}, self.principal.email)
        with self.assertRaises(InventoryApiError):
            gd.mutate({**payload, "riskReason": "", "version": gd.version()}, self.principal.email)
        with self.assertRaises(InventoryApiError) as caught:
            gd.mutate({**payload, "buyer": "另一采购", "version": before_version}, self.principal.email)
        self.assertEqual(caught.exception.status, 409)
        cleared = {"action": "item", "productCode": "00123", "leadDays": None, "bufferDays": None, "operatorName": "", "buyer": "", "risk": "", "riskReason": "", "version": gd.version()}
        gd.mutate(cleared, self.principal.email)
        with patch.object(gd, "_sales_query", return_value=self.sales()):
            restored = gd.monitor(self.principal, {})["items"][0]
        self.assertEqual((restored["leadDays"], restored["bufferDays"], restored["cycleSource"]), (12, 8, "供应商设置"))
        self.assertEqual((restored["operatorName"], restored["buyer"]), ("运营默认", "采购默认"))
        self.assertEqual((restored["risk"], restored["riskSource"]), ("urgent", "系统判定"))

    def test_pause_missing_coverage_and_snapshot_age_while_zero_cost_remains_valid(self):
        self.save_rows([{"productCode": "00123"}, {"productCode": "B", "active": False}])
        batch = self.batch()
        InventoryStockLine.objects.filter(warehouse="广东仓", product_code="00123").update(unit_cost_cents=0)
        with patch.object(gd, "_sales_query", return_value=self.sales(dataStartDate=self.today.isoformat())):
            result = gd.monitor(self.principal, {})
        self.assertEqual(result["watchCount"], 1)
        item = result["items"][0]
        self.assertIsNone(item["outbound30dQuantity"])
        self.assertIsNone(item["turnoverDays"])
        self.assertFalse(item["costMissing"])
        self.assertEqual((item["unitCostCents"], item["knownStockValueCents"]), (0, 0))
        self.assertEqual(item["risk"], "unknown")
        batch.snapshot_date = self.today - timedelta(days=4); batch.save()
        GuangdongSupplierCycle.objects.create(supplier="供应商甲", lead_days=1, buffer_days=0, updated_by="test")
        with patch.object(gd, "_sales_query", return_value=self.sales()): result = gd.monitor(self.principal, {})
        self.assertTrue(result["sync"]["inventoryStale"])
        self.assertEqual(result["items"][0]["risk"], "unknown")

    def test_sales_response_truncation_duplicates_and_revision_fence(self):
        self.save_rows([{"productCode": "00123"}]); self.batch()
        for sales in [self.sales(truncated=True), self.sales(rows=self.sales()["rows"] * 2), self.sales(rows=[{"productCode": "outsider", "warehouseKey": "广东"}])]:
            with patch.object(gd, "_sales_query", return_value=sales), self.assertRaises(InventoryApiError): gd.monitor(self.principal, {})
        with patch.object(gd, "_sales_query", return_value=self.sales()), patch.object(gd, "version", side_effect=["a", "b"]), self.assertRaises(InventoryApiError): gd.monitor(self.principal, {})

    def test_http_role_scope_and_invalid_parameters(self):
        factory = RequestFactory()
        viewer = Principal(email="viewer@example.invalid", display_name="Test", role="viewer", scope=None)
        with patch("inventory.views.verify_principal", return_value=viewer):
            response = views.imports(factory.post("/api/inventory/guangdong-monitor/import", data=json.dumps({}), content_type="application/json"))
            self.assertEqual(response.status_code, 403)
            response = views.items(factory.patch("/api/inventory/guangdong-monitor/items", data=json.dumps({}), content_type="application/json"))
            self.assertEqual(response.status_code, 403)
            self.assertEqual(views.monitor(factory.get("/api/inventory/guangdong-monitor?warehouse=京东仓")).status_code, 400)
        restricted = Principal(email="scope@example.invalid", display_name="Test", role="admin", scope={"platformNames": ["京东"]})
        with patch("inventory.views.verify_principal", return_value=restricted):
            self.assertEqual(views.watchlist(factory.get("/api/inventory/guangdong-monitor/watchlist")).status_code, 403)

    def test_postgres_constraints(self):
        if connection.vendor != "postgresql": self.skipTest("PostgreSQL镜像约束验证")
        from django.db import IntegrityError, transaction
        with self.assertRaises(IntegrityError), transaction.atomic():
            GuangdongSupplierCycle.objects.create(supplier="非法", lead_days=0, updated_by="test")
        with self.assertRaises(IntegrityError), transaction.atomic():
            GuangdongMonitorItem.objects.create(product_code="invalid-pair", lead_days_override=1, buffer_days_override=None, updated_by="test")
        with self.assertRaises(IntegrityError), transaction.atomic():
            GuangdongMonitorItem.objects.create(product_code="invalid-risk", risk_override="healthy", risk_reason_override=None, updated_by="test")

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_signed_http_preview_commit_replay_and_export_header(self):
        base = "/api/inventory/guangdong-monitor"
        body = json.dumps({"rows": [{"productCode": "00123"}]})
        response = self.client.post(base + "/preview", data=body, content_type="application/json", headers=signed_headers(base + "/preview", method="POST", body=body))
        self.assertEqual(response.status_code, 200, response.content)
        preview = response.json()
        self.assertRegex(response["X-Inventory-Data-Revision"], r"^\d+:[a-f0-9]{12}$")
        body = json.dumps({"action": "import", "rows": [{"productCode": "00123"}], "version": preview["version"], "contentHash": preview["contentHash"]})
        headers = signed_headers(base + "/import", method="POST", body=body, request_id="gd-write-request")
        first = self.client.post(base + "/import", data=body, content_type="application/json", headers=headers)
        self.assertEqual(first.status_code, 200, first.content)
        replay = self.client.post(base + "/import", data=body, content_type="application/json", headers=headers)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(replay["X-Teruisi-Write-Replay"], "1")
        response = self.client.get(base, headers=signed_headers(base))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertRegex(response["X-Inventory-Data-Revision"], r"^\d+:[a-f0-9]{12}$")
        item_body = json.dumps({"action": "item", "productCode": "00123", "leadDays": 18, "bufferDays": 6, "operatorName": "运营覆盖", "buyer": "采购覆盖", "risk": "warning", "riskReason": "HTTP人工调整", "version": response.json()["version"]})
        item_headers = signed_headers(base + "/items", method="PATCH", body=item_body, request_id="gd-item-write-request")
        item_response = self.client.patch(base + "/items", data=item_body, content_type="application/json", headers=item_headers)
        self.assertEqual(item_response.status_code, 200, item_response.content)
        item_replay = self.client.patch(base + "/items", data=item_body, content_type="application/json", headers=item_headers)
        self.assertEqual(item_replay["X-Teruisi-Write-Replay"], "1")
        response = self.client.get(base, headers=signed_headers(base))
        self.assertEqual(response.json()["items"][0]["operatorName"], "运营覆盖")
        self.assertEqual(response.json()["items"][0]["cycleSource"], "型号设置")
        self.assertEqual(response.json()["items"][0]["riskSource"], "型号设置")
        self.assertEqual(response.json()["items"][0]["riskReasonOverride"], "HTTP人工调整")
        url = base + "/export?kind=monitor&version=" + response.json()["version"]
        response = self.client.get(url, headers=signed_headers(url))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(len(response.json()["items"]), 1)
        bad = signed_headers(base); bad["X-Teruisi-Signature"] = "v1=" + "0" * 64
        self.assertEqual(self.client.get(base, headers=bad).status_code, 401)

    def test_real_sales_consumer_excludes_refunds_and_other_warehouses(self):
        self.save_rows([{"productCode": "00123"}]); self.batch()
        rows = []
        for index, days, warehouse, quantity in [(1, 100, "广东仓", 10), (2, 0, "广东仓", 30), (3, 0, "广东仓", -20), (4, 0, "广东仓-欧洲站", 900)]:
            when = (self.today - timedelta(days=days)).isoformat() + " 10:00:00"
            rows.append(make_line(index, f"gd-sale-{index}", product_code="00123", warehouse=warehouse, quantity=quantity, ship_time=when, line_ship_time=when, business_type="退款" if quantity < 0 else "销售"))
        SalesOrderLine.objects.bulk_create(rows)
        item = gd.monitor(self.principal, {})["items"][0]
        self.assertEqual(item["outbound30dQuantity"], 30)
        self.assertEqual(item["turnoverDays"], 100)

    def test_watchlist_accepts_jackyun_name_and_blocks_ambiguous_duplicates(self):
        ErpProductMaster.objects.create(product_code="LX-001", product_name="通用滤芯A", specification="20寸", brand="", category="滤芯", supplier="供应商甲", source_row_number=2, last_import_batch_id="test", created_at="", updated_at="")
        ErpProductMaster.objects.create(product_code="DUP-1", product_name="重名配件", specification="规格1", brand="", category="配件", supplier="供应商甲", source_row_number=3, last_import_batch_id="test", created_at="", updated_at="")
        ErpProductMaster.objects.create(product_code="DUP-2", product_name="重名配件", specification="规格2", brand="", category="配件", supplier="供应商甲", source_row_number=4, last_import_batch_id="test", created_at="", updated_at="")

        # Preview by productName, productInput (code + name), and code fallback to name
        by_name = gd.preview([{"productName": "通用滤芯A", "active": True, "notes": "按名录入"}])
        self.assertTrue(by_name["valid"], by_name["errors"])
        self.assertEqual(by_name["items"][0]["productCode"], "LX-001")
        self.assertEqual(by_name["items"][0]["matchedBy"], "productName")
        self.assertEqual(by_name["items"][0]["productName"], "通用滤芯A")

        # Committing with resolved productCode matches the exact same contentHash
        committed = gd.mutate({
            "action": "import",
            "rows": [{"productCode": "LX-001", "active": True, "notes": "按名录入"}],
            "version": by_name["version"],
            "contentHash": by_name["contentHash"],
            "source": "test",
        }, self.principal.email)
        self.assertEqual(committed["status"], "saved")
        self.assertTrue(GuangdongMonitorItem.objects.filter(product_code="LX-001").exists())

        mixed = gd.preview([
            {"productInput": "00123", "active": True, "notes": ""},
            {"productInput": "通用滤芯A", "active": True, "notes": "按名录入"},
        ])
        self.assertTrue(mixed["valid"], mixed["errors"])
        self.assertEqual({item["productCode"]: item["matchedBy"] for item in mixed["items"]}, {"00123": "productCode", "LX-001": "productName"})

        # Ambiguous duplicate Jackyun name fails closed with candidate codes
        ambiguous = gd.preview([{"productInput": "重名配件", "active": True, "notes": ""}])
        self.assertFalse(ambiguous["valid"])
        self.assertEqual(len(ambiguous["errors"]), 1)
        self.assertIn("DUP-1", ambiguous["errors"][0]["error"])
        self.assertIn("DUP-2", ambiguous["errors"][0]["error"])
        self.assertEqual([c["productCode"] for c in ambiguous["errors"][0]["candidates"]], ["DUP-1", "DUP-2"])

        # Mismatched code + name in 4-column input fails closed
        mismatch = gd.preview([{"productCode": "LX-001", "productName": "测试产品00123", "active": True, "notes": ""}])
        self.assertFalse(mismatch["valid"])
        self.assertIn("不一致", mismatch["errors"][0]["error"])

    def test_category_rules_keep_configured_categories_under_brand_filter(self):
        ErpProductMaster.objects.filter(product_code="00123").update(brand="志高", category="直饮机")
        ErpProductMaster.objects.create(product_code="LX-001", product_name="20寸滤芯", specification="20寸", brand="", category="滤芯", supplier="供应商甲", source_row_number=2, last_import_batch_id="test", created_at="", updated_at="")
        ErpProductMaster.objects.create(product_code="PJ-001", product_name="接头配件", specification="通用", brand="通用品牌", category="配件", supplier="供应商甲", source_row_number=3, last_import_batch_id="test", created_at="", updated_at="")
        ErpProductMaster.objects.create(product_code="OT-001", product_name="他牌机器", specification="10L", brand="其他品牌", category="开水器", supplier="供应商甲", source_row_number=4, last_import_batch_id="test", created_at="", updated_at="")
        self.save_rows([{"productCode": code} for code in ("00123", "LX-001", "PJ-001", "OT-001")])

        with patch.object(gd, "_sales_query", return_value=self.sales()):
            before = gd.monitor(self.principal, {"brands": ["志高"]})
        self.assertEqual([row["productCode"] for row in before["items"]], ["00123"])
        self.assertEqual(before["categoryRules"]["supplementCategories"], [])
        self.assertEqual(before["categoryRules"]["appliedCount"], 0)

        rules_before = gd.list_category_rules()
        self.assertIn("滤芯", rules_before["availableCategories"])
        self.assertIn("配件", rules_before["availableCategories"])

        saved = gd.mutate({
            "action": "category_rules",
            "supplementCategories": ["配件", "滤芯", "配件"],
            "version": rules_before["version"],
        }, self.principal.email)
        self.assertEqual(saved["status"], "saved")
        self.assertEqual(saved["summary"]["supplementCategories"], ["滤芯", "配件"])
        # Idempotent replay
        unchanged = gd.mutate({
            "action": "category_rules",
            "supplementCategories": ["滤芯", "配件"],
            "version": saved["version"],
        }, self.principal.email)
        self.assertEqual(unchanged["status"], "unchanged")
        # Version conflict
        with self.assertRaises(InventoryApiError) as caught:
            gd.mutate({"action": "category_rules", "supplementCategories": ["滤芯"], "version": rules_before["version"]}, self.principal.email)
        self.assertEqual(caught.exception.status, 409)

        with patch.object(gd, "_sales_query", return_value=self.sales()):
            after = gd.monitor(self.principal, {"brands": ["志高"]})
            only_filter = gd.monitor(self.principal, {"brands": ["志高"], "categories": ["滤芯"]})
        self.assertEqual({row["productCode"] for row in after["items"]}, {"00123", "LX-001", "PJ-001"})
        self.assertEqual(after["categoryRules"]["supplementCategories"], ["滤芯", "配件"])
        self.assertEqual(after["categoryRules"]["appliedCount"], 2)
        self.assertTrue(any("补充品类规则已启用" in text for text in after["disclosures"]))
        self.assertEqual([row["productCode"] for row in only_filter["items"]], ["LX-001"])

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_signed_http_category_rules_and_permissions(self):
        base = "/api/inventory/guangdong-monitor/category-rules"
        res = self.client.get(base, headers=signed_headers(base))
        self.assertEqual(res.status_code, 200, res.content)
        version = res.json()["version"]
        body = json.dumps({"action": "category_rules", "supplementCategories": ["滤芯"], "version": version})
        headers = signed_headers(base, method="PATCH", body=body, request_id="gd-cat-rule-1")
        first = self.client.patch(base, data=body, content_type="application/json", headers=headers)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()["summary"]["supplementCategories"], ["滤芯"])
        replay = self.client.patch(base, data=body, content_type="application/json", headers=headers)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(replay["X-Teruisi-Write-Replay"], "1")
        factory = RequestFactory()
        viewer = Principal(email="viewer@example.invalid", display_name="Test", role="viewer", scope=None)
        with patch("inventory.views.verify_principal", return_value=viewer):
            self.assertEqual(views.category_rules(factory.patch(base, data=body, content_type="application/json")).status_code, 403)

    def test_status_tags_exact_priority_order_and_followup_filtering(self):
        codes = ["S-NO", "S-URG", "S-FLW-WAIT", "S-FLW-REM", "S-WARN", "S-STALE", "S-OVER", "S-HLTH"]
        for idx, code in enumerate(codes, 10):
            ErpProductMaster.objects.create(
                product_code=code, product_name="排序测试" + code, specification="标准",
                supplier="供应商甲", source_row_number=idx, last_import_batch_id="test",
                created_at="", updated_at="",
            )
        self.save_rows([{"productCode": code} for code in codes])
        GuangdongSupplierCycle.objects.create(supplier="供应商甲", lead_days=10, buffer_days=7, updated_by="test")
        batch = InventoryImportBatch.objects.create(
            id="gd-order-stock", dataset="stock", source="test", file_name="order.xlsx",
            file_size_bytes=1, file_hash="1" * 64, raw_file_hash="2" * 64, content_hash="3" * 64,
            scope_key="order", sheet_name="test", snapshot_date=self.today,
            status="completed", completed_at=timezone.now(),
        )
        stock_setup = [
            ("S-NO", 0, 0),          # no_stock -> 缺
            ("S-URG", 80, 80),       # turnover 8d <= 10d -> 紧急
            ("S-FLW-WAIT", 0, 0),    # waiting_for_stock + auto no_stock -> 跟进
            ("S-FLW-REM", 50, 50),   # turnover 5d <= 10d + confirmed plan remaining > 0 -> 跟进
            ("S-WARN", 130, 130),    # turnover 13d in (10, 17) -> 预警
            ("S-STALE", 2000, 2000), # turnover 200d > 180d -> 低周转
            ("S-OVER", 60, 60),      # 0 sales in 30d -> unknown -> 积压
            ("S-HLTH", 300, 300),    # turnover 30d -> 健康
        ]
        for idx, (code, avail, on_hand) in enumerate(stock_setup, 1):
            InventoryStockLine.objects.create(
                batch_id=batch.id, row_key=f"ord-{code}", source_row_number=idx,
                snapshot_date=self.today, warehouse="广东仓", product_code=code,
                available_quantity=avail, on_hand_quantity=on_hand, unit_cost_cents=1000,
            )
        # Active waiting_for_stock plan on S-FLW-WAIT
        ReplenishmentPlanItem.objects.create(
            id="plan-wait", source_batch_id=batch.id, product_code="S-FLW-WAIT",
            product_name="排序测试S-FLW-WAIT", warehouse="广东仓", status="confirmed",
            order_date=self.today, suggested_quantity=50, planned_quantity=50,
            guangdong_health={"active": True, "batchId": batch.id, "snapshotDate": self.today.isoformat(), "quantity": 0},
        )
        # Confirmed plan with remaining > 0 on S-FLW-REM (even after guangdong_health released)
        ReplenishmentPlanItem.objects.create(
            id="plan-rem", source_batch_id=batch.id, product_code="S-FLW-REM",
            product_name="排序测试S-FLW-REM", warehouse="广东仓", status="confirmed",
            order_date=self.today, suggested_quantity=100, planned_quantity=100,
            guangdong_health={"active": False, "batchId": batch.id, "snapshotDate": self.today.isoformat(), "quantity": 50},
        )
        sales_rows = [
            {"productCode": code, "warehouseKey": gd._warehouse_key("广东仓"), "sales7dQuantity": 70, "sales15dQuantity": 150, "sales30dQuantity": 300}
            for code in codes if code != "S-OVER"
        ]
        sales_rows.append({"productCode": "S-OVER", "warehouseKey": gd._warehouse_key("广东仓"), "sales7dQuantity": 0, "sales15dQuantity": 0, "sales30dQuantity": 0})
        sales_payload = {"asOfDate": self.today.isoformat(), "dataStartDate": (self.today - timedelta(days=120)).isoformat(), "truncated": False, "rows": sales_rows}
        with patch.object(gd, "_sales_query", return_value=sales_payload):
            result = gd.monitor(self.principal, {})
            only_followup = gd.monitor(self.principal, {"tag": "followup"})
        ordered = [(row["productCode"], row["statusTagCode"], row["statusTag"], row["replenished"]) for row in result["items"]]
        self.assertEqual(ordered, [
            ("S-NO", "no_stock", "缺", False),
            ("S-URG", "urgent", "紧急", False),
            ("S-FLW-REM", "followup", "跟进", True),
            ("S-FLW-WAIT", "followup", "跟进", True),
            ("S-WARN", "warning", "预警", False),
            ("S-STALE", "stale", "低周转", False),
            ("S-OVER", "unknown", "积压", False),
            ("S-HLTH", "healthy", "", False),
        ])
        self.assertEqual([row["productCode"] for row in only_followup["items"]], ["S-FLW-REM", "S-FLW-WAIT"])
        tag_counts = {row["code"]: row["itemCount"] for row in result["tagDistribution"]}
        self.assertEqual(tag_counts, {"no_stock": 1, "urgent": 1, "followup": 2, "warning": 1, "stale": 1, "unknown": 1, "healthy": 1})
