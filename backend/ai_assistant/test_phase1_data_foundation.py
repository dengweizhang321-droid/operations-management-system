"""Unit tests for Phase 1 Batch 1 (1-A, 1-B, 1-D):
- Netshop SKU/SPU raw attributes + exact ERP mapping reader
- Codex multi-domain snapshot dataset handoff
- Market monthly daily-first source selector
- 30-case golden business caliber offline evaluator & live grader
"""
from __future__ import annotations

import json
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from ai_assistant import codex_dataset, codex_domain_datasets, pi_exports, pi_selection
from ai_assistant.caliber_eval import CALIBER_CASES_V1, cases_sha256, evaluate_answer, run_offline
from ai_assistant.pi_models import PiExport, PiFile, PiOperation, PiSession
from ai_assistant.policy import AiError, canonical, digest
from erp_reference.models import ErpComboItem, ErpProductMaster, ErpReferenceImportBatch
from market.source_selection import is_daily_period, is_monthly_period, select_monthly_source
from netshop.models import NetshopImportBatch, NetshopRow
from netshop.sku_attributes import read_sku_attributes, validate_sku_attributes_query
from sales.auth import Principal


ADMIN = Principal("local-admin@teruisi.local", "Admin", "admin", None)
ANALYST = Principal("analyst@example.invalid", "Analyst", "analyst", None)


class MarketSourceSelectionTests(SimpleTestCase):
    def test_daily_first_when_month_complete_else_monthly_lower_bound(self):
        self.assertTrue(is_daily_period("2026-11-01", "2026-11-01"))
        self.assertFalse(is_daily_period("2026-11-01", "2026-11-30"))
        self.assertTrue(is_monthly_period("2026-11-01", "2026-11-30"))
        self.assertFalse(is_monthly_period("2026-11-01", "2026-11-15"))

        full = select_monthly_source(30, 30, True)
        self.assertEqual(full["source"], "daily_sum")
        self.assertFalse(full["isLowerBound"])

        partial = select_monthly_source(20, 30, True)
        self.assertEqual(partial["source"], "monthly_top_snapshot")
        self.assertTrue(partial["isLowerBound"])

        missing = select_monthly_source(5, 30, False)
        self.assertEqual(missing["source"], "incomplete")
        self.assertTrue(missing["isLowerBound"])


class CaliberEvalTests(SimpleTestCase):
    def test_thirty_frozen_cases_all_pass_offline_verifier(self):
        self.assertEqual(len(CALIBER_CASES_V1), 30)
        self.assertEqual(len({c["id"] for c in CALIBER_CASES_V1}), 30)
        self.assertEqual(len(cases_sha256()), 64)
        report = run_offline()
        self.assertTrue(report["ok"], [r for r in report["results"] if not r["passed"]])
        self.assertEqual(report["passed"], 30)
        self.assertEqual(report["failed"], 0)

    def test_evaluate_answer_deterministic_graders(self):
        case = CALIBER_CASES_V1[0]  # sales-01-gross-margin-formula
        ok, _ = evaluate_answer(case, '```json\n{"grossMarginRate": 0.4}\n```')
        self.assertTrue(ok)
        bad, _ = evaluate_answer(case, '{"grossMarginRate": 0.3}')
        self.assertFalse(bad)
        invalid, _ = evaluate_answer(case, "not json")
        self.assertFalse(invalid)

    def test_management_command_offline_and_paid_guard(self):
        out = StringIO()
        call_command("run_ai_caliber_eval", "--json", stdout=out)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["passed"], 30)
        self.assertTrue(payload["ok"])
        with self.assertRaises(CommandError):
            call_command("run_ai_caliber_eval", "--mode", "live", "--model-id", "fake")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class NetshopSkuAttributesTests(TestCase):
    def setUp(self):
        now_iso = timezone.now().isoformat()
        self.erp_batch = ErpReferenceImportBatch.objects.create(
            id="erp-batch-1",
            source_key="products",
            source_label="ERP货品",
            file_name="erp.xlsx",
            file_size_bytes=100,
            file_hash="a" * 64,
            raw_file_hash="a" * 64,
            content_hash="a" * 64,
            scope_key="global",
            sheet_name="Sheet1",
            status="completed",
            row_count=1,
            created_at=timezone.now(),
            completed_at=timezone.now(),
        )
        ErpProductMaster.objects.create(
            product_code="TRS-FZY-KSQ-001",
            product_name="志高70L开水器",
            brand="志高",
            specification="70L/H-220V",
            barcode="6900001",
            category="开水器",
            supplier="测试工厂",
            product_status="在售",
            source_row_number=1,
            last_import_batch_id=self.erp_batch.id,
            created_at=now_iso,
            updated_at=now_iso,
        )
        ErpComboItem.objects.create(
            parent_code="TRS-COMBO-001",
            parent_name="开水器+底座套装",
            child_code="TRS-FZY-KSQ-001",
            child_name="志高70L开水器",
            child_quantity_milli=1000,
            source_row_number=2,
            last_import_batch_id=self.erp_batch.id,
        )
        self.master_batch = NetshopImportBatch.objects.create(
            id="jd-master-1",
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop_name="志高自营店",
            snapshot_date="2026-12-15",
            file_name="jd_master.xlsx",
            file_size_bytes=200,
            file_hash="b" * 64,
            raw_file_hash="b" * 64,
            content_hash="b" * 64,
            scope_key="jd-self",
            sheet_name="Sheet1",
            status="completed",
            row_count=2,
            created_at=now_iso,
            completed_at=now_iso,
        )
        self.yimei_batch = NetshopImportBatch.objects.create(
            id="jd-yimei-1",
            source="jd_yimei_sku",
            dataset="yimei_sku",
            platform="京东",
            shop_name="志高自营店",
            snapshot_date="2026-12-15",
            file_name="yimei.xlsx",
            file_size_bytes=200,
            file_hash="c" * 64,
            raw_file_hash="c" * 64,
            content_hash="c" * 64,
            scope_key="jd-self-yimei",
            sheet_name="Sheet1",
            status="completed",
            row_count=1,
            created_at=now_iso,
            completed_at=now_iso,
        )
        NetshopRow.objects.create(
            source_row_key="jd-master-sku-1",
            source_row_hash="d" * 64,
            first_import_batch_id=self.master_batch.id,
            last_import_batch_id=self.master_batch.id,
            source_row_number=1,
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop_name="志高自营店",
            snapshot_date="2026-12-15",
            sku_id="100038113446",
            spu_id="100038113490",
            product_code="TRS-FZY-KSQ-001",
            product_name="志高商用开水器",
            product_status="上架",
            raw_json={
                "SKU商家编码": "TRS-FZY-KSQ-001",
                "京东价": "1999",
                "品牌": "志高",
                "商品状态": "上架",
            },
        )
        NetshopRow.objects.create(
            source_row_key="jd-master-sku-2",
            source_row_hash="e" * 64,
            first_import_batch_id=self.master_batch.id,
            last_import_batch_id=self.master_batch.id,
            source_row_number=2,
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop_name="志高自营店",
            snapshot_date="2026-12-15",
            sku_id="100038113447",
            spu_id="100038113490",
            product_code="TRS-COMBO-001",
            product_name="志高商用开水器套装",
            product_status="上架",
            raw_json={
                "SKU商家编码": "TRS-COMBO-001",
                "颜色名称": "70L/H 套装款",
            },
        )
        NetshopRow.objects.create(
            source_row_key="jd-yimei-sku-1",
            source_row_hash="f" * 64,
            first_import_batch_id=self.yimei_batch.id,
            last_import_batch_id=self.yimei_batch.id,
            source_row_number=1,
            source="jd_yimei_sku",
            dataset="yimei_sku",
            platform="京东",
            shop_name="志高自营店",
            snapshot_date="2026-12-15",
            sku_id="100038113446",
            spu_id="100038113490",
            product_code="TRS-FZY-KSQ-001",
            image_url="https://img.example.invalid/100038113446.jpg",
            raw_json={
                "颜色名称": "70L/H 标准款-220V丨可供100人",
                "销售属性": "标准款",
                "到手价": "1899",
            },
        )

    def test_spu_query_merges_yimei_raw_attributes_and_exact_erp_goods_and_combo(self):
        spec = validate_sku_attributes_query(
            sku_ids=[], spu_ids=["100038113490"], q=None, platform="京东", shop_name="志高自营店", limit=20
        )
        payload = read_sku_attributes(spec, ["京东"])
        self.assertEqual(payload["status"], "complete")
        self.assertEqual(payload["returned"], 2)
        by_sku = {item["skuId"]: item for item in payload["items"]}
        first = by_sku["100038113446"]
        self.assertEqual(first["attributes"]["colorName"], "70L/H 标准款-220V丨可供100人")
        self.assertEqual(first["attributes"]["salesSpec"], "标准款")
        self.assertEqual(first["attributes"]["observedPrices"]["到手价"], "1899")
        self.assertEqual(first["attributes"]["observedPrices"]["京东价"], "1999")
        self.assertEqual(first["erpMapping"]["status"], "goods")
        self.assertEqual(first["erpMapping"]["erpProductCode"], "TRS-FZY-KSQ-001")

        second = by_sku["100038113447"]
        self.assertEqual(second["attributes"]["colorName"], "70L/H 套装款")
        self.assertEqual(second["erpMapping"]["status"], "combo")
        self.assertEqual(len(second["erpMapping"]["children"]), 1)


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexDomainDatasetsTests(SimpleTestCase):
    def test_domain_dataset_validation_and_authorization_fences(self):
        self.assertTrue(codex_domain_datasets.is_domain_dataset("inventory_health"))
        self.assertTrue(codex_domain_datasets.is_domain_dataset("sales_subdivisions"))
        self.assertTrue(codex_domain_datasets.is_domain_dataset("netshop_sku_attributes"))
        self.assertIn("request_codex_domain_dataset", pi_selection.CODEX_DATASET_TOOLS)
        self.assertNotIn("request_codex_domain_dataset", pi_selection.CODEX_SHOP_TOOLS)

        self.assertEqual(codex_dataset.projection("inventory_health", "snapshot", {}, None), ["snapshot"])
        with self.assertRaises(AiError):
            codex_dataset.projection("inventory_health", "items", {}, None)
        with self.assertRaises(AiError):
            codex_domain_datasets.authorize(ANALYST, None)
        with self.assertRaises(AiError):
            codex_domain_datasets.authorize(ADMIN, {"platform": "京东", "shop": "志高自营店"})
        codex_domain_datasets.authorize(ADMIN, None)

    def test_build_snapshot_produces_verifiable_manifest(self):
        request = {
            "dataset": "inventory_health",
            "query": {},
            "collection": "snapshot",
            "columns": ["snapshot"],
            "codexReference": True,
        }
        envelope = {
            "source": {"domain": "inventory", "tool": "get_inventory_health"},
            "dataCutoffDate": "2026-12-15",
            "queriedAt": "2026-12-16T10:00:00+08:00",
            "freshness": {"inventory": {"asOf": "2026-12-15"}},
            "data": {"sourceRevision": "12:abcdef123456", "items": [{"code": "A", "qty": 10}], "truncated": False},
        }
        raw, manifest = codex_domain_datasets.build_snapshot("inventory_health", request, envelope)
        self.assertEqual(manifest["snapshotMode"], "domain_snapshot")
        self.assertEqual(manifest["rows"], 1)
        self.assertEqual(manifest["dataCutoffDate"], "2026-12-15")
        self.assertEqual(manifest["querySha256"], digest(request))
        self.assertTrue(raw)
