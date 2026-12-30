from __future__ import annotations

from datetime import date
import importlib
import json
from unittest.mock import MagicMock, patch

from django.test import TestCase

from erp_reference.cost_history import (
    get_effective_cost,
    get_effective_costs_bulk,
    list_cost_history,
    resolve_effective_costs_with_combo_bom,
    upsert_cost_version,
)
from erp_reference.errors import ErpReferenceApiError
from erp_reference.import_service import IMPORT_VERSION, content_hash, import_payload
from erp_reference.models import (
    ErpComboItem,
    ErpProductCostHistory,
    ErpReferenceWriteAuthority,
)
from sales.models import SalesDataRevision
from sales.tests.factories import TEST_SECRET, signed_headers


class ErpProductCostHistoryTests(TestCase):
    def test_version_lifecycle_effective_date_lookup_and_closing_prior(self) -> None:
        v1, created1 = upsert_cost_version(
            "ZG-100",
            date(2026, 1, 1),
            12_500,
            source_kind="erp_import",
            source_ref="batch-jan",
            created_by="admin@example.test",
        )
        self.assertTrue(created1)
        self.assertIsNone(v1.effective_to)

        # Effective before start -> None
        self.assertIsNone(get_effective_cost("ZG-100", "2025-12-31"))
        # Effective on start and later -> v1
        self.assertEqual(get_effective_cost("ZG-100", "2026-01-01").unit_cost_cents, 12_500)  # type: ignore[union-attr]
        self.assertEqual(get_effective_cost("ZG-100", "2026-06-15").unit_cost_cents, 12_500)  # type: ignore[union-attr]

        # Insert newer version from 2026-05-01 -> v1 cleanly closed at 2026-04-30
        v2, created2 = upsert_cost_version(
            "ZG-100",
            "2026-05-01",
            13_200,
            source_kind="finance_workbook",
            source_ref="2026-05",
            created_by="finance@example.test",
        )
        self.assertTrue(created2)
        v1.refresh_from_db()
        self.assertEqual(v1.effective_to, date(2026, 4, 30))
        self.assertIsNone(v2.effective_to)

        # Boundary checks
        self.assertEqual(get_effective_cost("ZG-100", "2026-04-30").unit_cost_cents, 12_500)  # type: ignore[union-attr]
        self.assertEqual(get_effective_cost("ZG-100", "2026-05-01").unit_cost_cents, 13_200)  # type: ignore[union-attr]
        self.assertEqual(get_effective_cost("ZG-100", "2026-12-31").unit_cost_cents, 13_200)  # type: ignore[union-attr]

        # Update existing version in place
        v2_upd, created_upd = upsert_cost_version(
            "ZG-100",
            "2026-05-01",
            13_400,
            source_kind="manual_backfill",
            source_ref="adj-1",
            created_by="admin@example.test",
        )
        self.assertFalse(created_upd)
        self.assertEqual(v2_upd.id, v2.id)
        self.assertEqual(get_effective_cost("ZG-100", "2026-05-10").unit_cost_cents, 13_400)  # type: ignore[union-attr]

        # Backfill an earlier version before 2026-01-01 -> automatically bounded to 2025-12-31
        v0, created0 = upsert_cost_version(
            "ZG-100",
            "2025-07-01",
            11_800,
            source_kind="manual_backfill",
        )
        self.assertTrue(created0)
        self.assertEqual(v0.effective_to, date(2025, 12, 31))
        self.assertEqual(get_effective_cost("ZG-100", "2025-09-01").unit_cost_cents, 11_800)  # type: ignore[union-attr]
        self.assertEqual(get_effective_cost("ZG-100", "2026-01-01").unit_cost_cents, 12_500)  # type: ignore[union-attr]

        history = list_cost_history("ZG-100")
        self.assertEqual([h["effectiveFrom"] for h in history], ["2026-05-01", "2026-01-01", "2025-07-01"])

    def test_bulk_lookup_and_validation(self) -> None:
        upsert_cost_version("SKU-A", "2026-01-01", 5_000)
        upsert_cost_version("SKU-A", "2026-03-01", 5_500)
        upsert_cost_version("SKU-B", "2026-02-01", 8_000)

        feb = get_effective_costs_bulk(["SKU-A", "SKU-B", "SKU-MISSING"], "2026-02-15")
        self.assertEqual(set(feb.keys()), {"SKU-A", "SKU-B"})
        self.assertEqual(feb["SKU-A"].unit_cost_cents, 5_000)
        self.assertEqual(feb["SKU-B"].unit_cost_cents, 8_000)

        with self.assertRaises(ErpReferenceApiError):
            upsert_cost_version("", "2026-01-01", 100)
        with self.assertRaises(ErpReferenceApiError):
            upsert_cost_version("SKU-C", "2026-01-01", -1)
        with self.assertRaises(ErpReferenceApiError):
            upsert_cost_version("SKU-C", "2026-01-01", 100, source_kind="unknown")
        with self.assertRaises(ErpReferenceApiError):
            upsert_cost_version("SKU-C", "2026-02-01", 100, effective_to="2026-01-31")
        self.assertEqual(ErpProductCostHistory.objects.filter(product_code="SKU-C").count(), 0)

    def test_explicit_effective_to_cannot_overlap_later_version_on_insert_or_update(self) -> None:
        upsert_cost_version("SKU-OVERLAP", "2026-06-01", 20_000)

        # Insert earlier version with explicit effective_to overlapping 2026-06-01 -> rejected
        with self.assertRaises(ErpReferenceApiError):
            upsert_cost_version(
                "SKU-OVERLAP",
                "2026-01-01",
                18_000,
                effective_to="2026-06-01",
            )
        with self.assertRaises(ErpReferenceApiError):
            upsert_cost_version(
                "SKU-OVERLAP",
                "2026-01-01",
                18_000,
                effective_to="2026-07-01",
            )
        self.assertEqual(ErpProductCostHistory.objects.filter(product_code="SKU-OVERLAP").count(), 1)

        # Insert earlier version with non-overlapping effective_to (2026-05-31) -> succeeds
        v_early, created = upsert_cost_version(
            "SKU-OVERLAP",
            "2026-01-01",
            18_000,
            effective_to="2026-05-31",
        )
        self.assertTrue(created)
        self.assertEqual(v_early.effective_to, date(2026, 5, 31))

        # Update earlier version with overlapping explicit effective_to -> rejected, DB untouched
        with self.assertRaises(ErpReferenceApiError):
            upsert_cost_version(
                "SKU-OVERLAP",
                "2026-01-01",
                18_500,
                effective_to="2026-06-15",
            )
        v_early.refresh_from_db()
        self.assertEqual(v_early.unit_cost_cents, 18_000)
        self.assertEqual(v_early.effective_to, date(2026, 5, 31))

    def test_migration_reader_grant_sql_guarded_by_pg_vendor_and_role(self) -> None:
        mig = importlib.import_module("erp_reference.migrations.0004_erp_product_cost_history")
        sqlite_editor = MagicMock()
        sqlite_editor.connection.vendor = "sqlite"
        mig.grant_reader(None, sqlite_editor)
        sqlite_editor.connection.cursor.assert_not_called()

        pg_editor = MagicMock()
        pg_editor.connection.vendor = "postgresql"
        cursor = MagicMock()
        cursor.fetchone.return_value = (1,)
        pg_editor.connection.cursor.return_value.__enter__.return_value = cursor
        mig.grant_reader(None, pg_editor)
        self.assertEqual(cursor.execute.call_count, 2)
        sql_str = str(cursor.execute.call_args_list[1].args[0])
        self.assertIn("GRANT SELECT", sql_str)
        self.assertIn("erp_product_cost_history", sql_str)
        self.assertIn("teruisi_erp_reference_reader", sql_str)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_products_import_records_cost_history_and_http_lookup_upsert_endpoints(self) -> None:
        import uuid
        from django.utils import timezone

        SalesDataRevision.objects.get_or_create(
            domain="erp",
            defaults={"revision": 1, "source_digest": "a" * 64},
        )
        ErpReferenceWriteAuthority.objects.update_or_create(
            id=1,
            defaults={
                "status": "postgres",
                "authority_epoch": uuid.UUID("33333333-3333-4333-8333-333333333333"),
                "cutover_id": "erp-cost-test-cutover",
                "migration_verify_run_id": "erp-cost-test-verify",
                "activated_at": timezone.now(),
            },
        )

        payload = {
            "version": IMPORT_VERSION,
            "source": "products",
            "fileName": "erp-products.xlsx",
            "fileSizeBytes": 1024,
            "rawFileHash": "b" * 64,
            "sheetName": "货品档案",
            "sourceRowCount": 1,
            "warnings": [],
            "totals": {},
            "rows": [
                {
                    "productCode": "ZG-AUTO-1",
                    "productName": "自动成本测试机",
                    "brand": "志高",
                    "specification": "标准款",
                    "barcode": "",
                    "category": "净水设备",
                    "supplier": "主供应商",
                    "productStatus": "在售",
                    "sourceRowNumber": 2,
                    "unitCostCents": 15_600,
                    "effectiveFrom": "2026-12-01",
                }
            ],
        }
        imp_res = import_payload(payload, "admin@example.test")
        self.assertEqual(imp_res["status"], "imported")
        self.assertEqual(imp_res["costHistoryRecordedCount"], 1)
        row = get_effective_cost("ZG-AUTO-1", "2026-12-15")
        self.assertIsNotNone(row)
        self.assertEqual(row.unit_cost_cents, 15_600)  # type: ignore[union-attr]
        self.assertEqual(row.source_kind, "erp_import")  # type: ignore[union-attr]

        # Re-importing identical cost records 0 new history rows
        dup_res = import_payload(payload, "admin@example.test")
        self.assertEqual(dup_res["status"], "duplicate")
        self.assertEqual(dup_res["costHistoryRecordedCount"], 0)

        # GET lookup endpoint
        lookup_url = "/api/erp-reference/cost-history/lookup?productCode=ZG-AUTO-1&targetDate=2026-12-15&includeHistory=1"
        get_resp = self.client.get(
            lookup_url,
            headers=signed_headers(lookup_url, method="GET", role="viewer", request_id="ch-get-1"),
        )
        self.assertEqual(get_resp.status_code, 200, get_resp.content)
        data = get_resp.json()
        self.assertEqual(data["matchedCount"], 1)
        self.assertEqual(data["item"]["unitCostCents"], 15_600)
        self.assertEqual(len(data["history"]["ZG-AUTO-1"]), 1)

        # POST upsert endpoint: non-admin forbidden, admin succeeds (default sourceKind -> manual_backfill)
        upsert_body = json.dumps(
            {
                "productCode": "ZG-AUTO-1",
                "effectiveFrom": "2026-12-20",
                "unitCostCents": 16_200,
                "sourceRef": "adj-20261220",
            },
            separators=(",", ":"),
        ).encode("utf-8")
        op_resp = self.client.post(
            "/api/erp-reference/cost-history",
            data=upsert_body,
            content_type="application/json",
            headers=signed_headers(
                "/api/erp-reference/cost-history",
                method="POST",
                body=upsert_body,
                role="operator",
                request_id="ch-up-deny",
            ),
        )
        self.assertEqual(op_resp.status_code, 403)

        admin_resp = self.client.post(
            "/api/erp-reference/cost-history",
            data=upsert_body,
            content_type="application/json",
            headers=signed_headers(
                "/api/erp-reference/cost-history",
                method="POST",
                body=upsert_body,
                role="admin",
                request_id="ch-up-ok",
            ),
        )
        self.assertEqual(admin_resp.status_code, 201, admin_resp.content)
        self.assertEqual(admin_resp.json()["createdCount"], 1)
        self.assertEqual(get_effective_cost("ZG-AUTO-1", "2026-12-20").unit_cost_cents, 16_200)  # type: ignore[union-attr]

        # GET /api/erp-reference/cost-history (short read path alongside /cost-history/lookup)
        short_get_url = "/api/erp-reference/cost-history?productCode=ZG-AUTO-1&targetDate=2026-12-20&includeHistory=1"
        short_get_resp = self.client.get(
            short_get_url,
            headers=signed_headers(short_get_url, method="GET", role="viewer", request_id="ch-short-get-1"),
        )
        self.assertEqual(short_get_resp.status_code, 200, short_get_resp.content)
        short_data = short_get_resp.json()
        self.assertEqual(short_data["matchedCount"], 1)
        self.assertEqual(short_data["item"]["unitCostCents"], 16_200)
        self.assertEqual(len(short_data["history"]["ZG-AUTO-1"]), 2)

        # PUT /api/erp-reference/cost-history updates existing version cleanly
        put_body = json.dumps(
            {
                "productCode": "ZG-AUTO-1",
                "effectiveFrom": "2026-12-20",
                "unitCostCents": 16_800,
                "sourceRef": "put-update-20261220",
            },
            separators=(",", ":"),
        ).encode("utf-8")
        put_resp = self.client.put(
            "/api/erp-reference/cost-history",
            data=put_body,
            content_type="application/json",
            headers=signed_headers(
                "/api/erp-reference/cost-history",
                method="PUT",
                body=put_body,
                role="admin",
                request_id="ch-put-ok",
            ),
        )
        self.assertEqual(put_resp.status_code, 200, put_resp.content)
        self.assertEqual(put_resp.json()["updatedCount"], 1)
        self.assertEqual(get_effective_cost("ZG-AUTO-1", "2026-12-20").unit_cost_cents, 16_800)  # type: ignore[union-attr]

        # Verify read_patterns explicitly includes both cost-history and cost-history/lookup
        from erp_reference import urls as erp_urls

        read_routes = {str(p.pattern) for p in erp_urls.read_patterns}
        self.assertIn("cost-history", read_routes)
        self.assertIn("cost-history/lookup", read_routes)

    def test_products_duplicate_import_updates_cost_without_changing_master_hash_or_polluting_zero(self) -> None:
        import uuid
        from django.utils import timezone

        SalesDataRevision.objects.get_or_create(
            domain="erp",
            defaults={"revision": 1, "source_digest": "a" * 64},
        )
        ErpReferenceWriteAuthority.objects.update_or_create(
            id=1,
            defaults={
                "status": "postgres",
                "authority_epoch": uuid.UUID("44444444-4444-4444-8444-444444444444"),
                "cutover_id": "erp-cost-dup-cutover",
                "migration_verify_run_id": "erp-cost-dup-verify",
                "activated_at": timezone.now(),
            },
        )

        base_row = {
            "productCode": "ZG-DUP-1",
            "productName": "成本幂等测试机",
            "brand": "志高",
            "specification": "标准",
            "barcode": "6900000000001",
            "category": "净水设备",
            "supplier": "主供应商",
            "productStatus": "在售",
            "sourceRowNumber": 2,
        }
        base_payload = {
            "version": IMPORT_VERSION,
            "source": "products",
            "fileName": "erp-products-base.xlsx",
            "fileSizeBytes": 1024,
            "rawFileHash": "c" * 64,
            "sheetName": "货品档案",
            "sourceRowCount": 1,
            "warnings": [],
            "totals": {"sourceRowCount": 1, "productCount": 1, "costRowCount": 0},
            "rows": [base_row],
        }
        first_res = import_payload(base_payload, "admin@example.test")
        self.assertEqual(first_res["status"], "imported")
        self.assertEqual(first_res["costHistoryRecordedCount"], 0)
        self.assertEqual(ErpProductCostHistory.objects.filter(product_code="ZG-DUP-1").count(), 0)
        first_digest = first_res["batch"]["totals"]["contentHash"]
        self.assertEqual(first_digest, content_hash("products", [base_row]))

        # Duplicate master with zero cost -> still duplicate, zero cost NOT written
        zero_cost_payload = {
            **base_payload,
            "rawFileHash": "d" * 64,
            "rows": [{**base_row, "unitCostCents": 0, "effectiveFrom": "2026-12-01"}],
        }
        zero_res = import_payload(zero_cost_payload, "admin@example.test")
        self.assertEqual(zero_res["status"], "duplicate")
        self.assertEqual(zero_res["costHistoryRecordedCount"], 0)
        self.assertEqual(zero_res["message"], "全部标准化 ERP 业务资料与当前数据一致，无需重复导入")
        self.assertEqual(ErpProductCostHistory.objects.filter(product_code="ZG-DUP-1").count(), 0)

        # Duplicate master adding a positive cost -> duplicate status, records 1 cost history row
        add_cost_payload = {
            **base_payload,
            "rawFileHash": "e" * 64,
            "totals": {"sourceRowCount": 1, "productCount": 1, "costRowCount": 1},
            "rows": [{**base_row, "unitCostCents": 18_500, "effectiveFrom": "2026-12-01"}],
        }
        add_res = import_payload(add_cost_payload, "admin@example.test")
        self.assertEqual(add_res["status"], "duplicate")
        self.assertEqual(add_res["costHistoryRecordedCount"], 1)
        self.assertEqual(add_res["message"], "货品主数据与当前数据一致，已同步更新 1 条货品成本历史")
        self.assertEqual(add_res["batch"]["totals"]["contentHash"], first_digest)
        self.assertEqual(get_effective_cost("ZG-DUP-1", "2026-12-10").unit_cost_cents, 18_500)  # type: ignore[union-attr]

        # Duplicate master updating cost on a later date -> closes prior and records new version
        upd_cost_payload = {
            **base_payload,
            "rawFileHash": "f" * 64,
            "totals": {"sourceRowCount": 1, "productCount": 1, "costRowCount": 1},
            "rows": [{**base_row, "unitCostCents": 19_200, "effectiveFrom": "2026-12-15"}],
        }
        upd_res = import_payload(upd_cost_payload, "admin@example.test")
        self.assertEqual(upd_res["status"], "duplicate")
        self.assertEqual(upd_res["costHistoryRecordedCount"], 1)
        self.assertEqual(upd_res["message"], "货品主数据与当前数据一致，已同步更新 1 条货品成本历史")
        self.assertEqual(get_effective_cost("ZG-DUP-1", "2026-12-14").unit_cost_cents, 18_500)  # type: ignore[union-attr]
        self.assertEqual(get_effective_cost("ZG-DUP-1", "2026-12-15").unit_cost_cents, 19_200)  # type: ignore[union-attr]

    def test_sync_imported_product_costs_prefetches_in_bulk_per_day(self) -> None:
        from erp_reference import import_service

        upsert_cost_version("BULK-1", "2026-12-01", 10_000)
        upsert_cost_version("BULK-2", "2026-12-01", 20_000)

        entries = [
            ("BULK-1", date(2026, 12, 10), 10_000, "CNY"),  # unchanged -> skip
            ("BULK-2", date(2026, 12, 10), 21_000, "CNY"),  # changed -> upsert
            ("BULK-3", date(2026, 12, 10), 30_000, "CNY"),  # new -> upsert
        ]
        with (
            patch(
                "erp_reference.import_service.get_effective_costs_bulk",
                wraps=get_effective_costs_bulk,
            ) as bulk_spy,
            patch(
                "erp_reference.import_service.get_effective_cost",
                wraps=get_effective_cost,
            ) as single_spy,
        ):
            recorded = import_service._sync_imported_product_costs(
                entries, batch_id="products:batch-bulk", actor_email="admin@example.test"
            )
        self.assertEqual(recorded, 2)
        self.assertEqual(bulk_spy.call_count, 1)
        self.assertEqual(single_spy.call_count, 0)
        self.assertEqual(get_effective_cost("BULK-1", "2026-12-10").unit_cost_cents, 10_000)  # type: ignore[union-attr]
        self.assertEqual(get_effective_cost("BULK-2", "2026-12-10").unit_cost_cents, 21_000)  # type: ignore[union-attr]
        self.assertEqual(get_effective_cost("BULK-3", "2026-12-10").unit_cost_cents, 30_000)  # type: ignore[union-attr]

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_combo_bom_cost_penetration_fail_closed_and_lookup_endpoints(self) -> None:
        SalesDataRevision.objects.get_or_create(
            domain="erp",
            defaults={"revision": 1, "source_digest": "a" * 64},
        )

        # Child costs
        upsert_cost_version("CHILD-A", "2026-01-01", 1_001, effective_to="2026-06-30")
        upsert_cost_version("CHILD-B", "2026-03-01", 2_500)  # open-ended
        upsert_cost_version("CHILD-HALF-1", "2026-02-01", 101)
        upsert_cost_version("CHILD-HALF-2", "2026-02-15", 101)
        upsert_cost_version("CHILD-USD", "2026-01-01", 3_000, cost_currency="USD")
        upsert_cost_version("DIRECT-PARENT", "2026-01-01", 9_999)

        # 1) Complete combo with fractional + integer ratios:
        #    1001 * 1.5 + 2500 * 2.0 = 1501.5 + 5000 = 6501.5 -> ROUND_HALF_UP -> 6502
        ErpComboItem.objects.create(
            parent_code="COMBO-FULL",
            parent_name="商用净水套装",
            child_code="CHILD-A",
            child_name="主机",
            child_quantity_milli=1_500,
            source_row_number=2,
            last_import_batch_id="combo-b1",
        )
        ErpComboItem.objects.create(
            parent_code="COMBO-FULL",
            parent_name="商用净水套装",
            child_code="CHILD-B",
            child_name="滤芯",
            child_quantity_milli=2_000,
            source_row_number=3,
            last_import_batch_id="combo-b1",
        )

        # 2) Two fractional halves whose exact sum is integer (50.5 + 50.5 = 101, not 102)
        ErpComboItem.objects.create(
            parent_code="COMBO-EXACT-SUM",
            child_code="CHILD-HALF-1",
            child_quantity_milli=500,
            source_row_number=4,
            last_import_batch_id="combo-b1",
        )
        ErpComboItem.objects.create(
            parent_code="COMBO-EXACT-SUM",
            child_code="CHILD-HALF-2",
            child_quantity_milli=500,
            source_row_number=5,
            last_import_batch_id="combo-b1",
        )

        # 3) Partial combo: one child has cost, one child missing cost -> MUST fail closed
        ErpComboItem.objects.create(
            parent_code="COMBO-PARTIAL",
            child_code="CHILD-A",
            child_quantity_milli=1_000,
            source_row_number=6,
            last_import_batch_id="combo-b1",
        )
        ErpComboItem.objects.create(
            parent_code="COMBO-PARTIAL",
            child_code="CHILD-NO-COST",
            child_quantity_milli=1_000,
            source_row_number=7,
            last_import_batch_id="combo-b1",
        )

        # 4) Mixed currency combo -> MUST fail closed
        ErpComboItem.objects.create(
            parent_code="COMBO-MIXED-CCY",
            child_code="CHILD-A",
            child_quantity_milli=1_000,
            source_row_number=8,
            last_import_batch_id="combo-b1",
        )
        ErpComboItem.objects.create(
            parent_code="COMBO-MIXED-CCY",
            child_code="CHILD-USD",
            child_quantity_milli=1_000,
            source_row_number=9,
            last_import_batch_id="combo-b1",
        )

        # 5) Self-referencing combo -> MUST fail closed
        ErpComboItem.objects.create(
            parent_code="COMBO-SELF",
            child_code="COMBO-SELF",
            child_quantity_milli=1_000,
            source_row_number=10,
            last_import_batch_id="combo-b1",
        )
        ErpComboItem.objects.create(
            parent_code="COMBO-SELF",
            child_code="CHILD-A",
            child_quantity_milli=1_000,
            source_row_number=11,
            last_import_batch_id="combo-b1",
        )

        # 6) Direct cost on combo parent takes precedence over BOM
        ErpComboItem.objects.create(
            parent_code="DIRECT-PARENT",
            child_code="CHILD-A",
            child_quantity_milli=1_000,
            source_row_number=12,
            last_import_batch_id="combo-b1",
        )

        resolved_apr = resolve_effective_costs_with_combo_bom(
            [
                "COMBO-FULL",
                "COMBO-EXACT-SUM",
                "COMBO-PARTIAL",
                "COMBO-MIXED-CCY",
                "COMBO-SELF",
                "DIRECT-PARENT",
                "UNKNOWN-CODE",
            ],
            "2026-04-15",
        )
        self.assertEqual(set(resolved_apr.keys()), {"COMBO-FULL", "COMBO-EXACT-SUM", "DIRECT-PARENT"})

        full = resolved_apr["COMBO-FULL"]
        self.assertEqual(full["productCode"], "COMBO-FULL")
        self.assertEqual(full["unitCostCents"], 6_502)
        self.assertEqual(full["costCurrency"], "CNY")
        self.assertEqual(full["effectiveFrom"], "2026-03-01")
        self.assertEqual(full["effectiveTo"], "2026-06-30")
        self.assertEqual(full["sourceKind"], "combo_bom")
        self.assertEqual(full["sourceRef"], "combo_bom:COMBO-FULL")
        self.assertEqual(full["resolvedVia"], "combo_bom")
        self.assertEqual(len(full["bomComponents"]), 2)

        exact_sum = resolved_apr["COMBO-EXACT-SUM"]
        self.assertEqual(exact_sum["unitCostCents"], 101)
        self.assertEqual(exact_sum["effectiveFrom"], "2026-02-15")
        self.assertIsNone(exact_sum["effectiveTo"])

        direct = resolved_apr["DIRECT-PARENT"]
        self.assertEqual(direct["unitCostCents"], 9_999)
        self.assertEqual(direct["sourceKind"], "erp_import")

        # Historical boundary checks for COMBO-FULL (valid [2026-03-01, 2026-06-30])
        self.assertNotIn("COMBO-FULL", resolve_effective_costs_with_combo_bom(["COMBO-FULL"], "2026-02-28"))
        self.assertEqual(
            resolve_effective_costs_with_combo_bom(["COMBO-FULL"], "2026-03-01")["COMBO-FULL"]["unitCostCents"],
            6_502,
        )
        self.assertEqual(
            resolve_effective_costs_with_combo_bom(["COMBO-FULL"], "2026-06-30")["COMBO-FULL"]["unitCostCents"],
            6_502,
        )
        self.assertNotIn("COMBO-FULL", resolve_effective_costs_with_combo_bom(["COMBO-FULL"], "2026-07-01"))

        # HTTP GET /api/erp-reference/cost-history/lookup
        get_url = "/api/erp-reference/cost-history/lookup?productCodes=COMBO-FULL,COMBO-PARTIAL,CHILD-B&targetDate=2026-04-15"
        get_resp = self.client.get(
            get_url,
            headers=signed_headers(get_url, method="GET", role="viewer", request_id="bom-get-1"),
        )
        self.assertEqual(get_resp.status_code, 200, get_resp.content)
        get_data = get_resp.json()
        self.assertEqual(get_data["matchedCount"], 2)
        self.assertEqual(get_data["costs"]["COMBO-FULL"]["unitCostCents"], 6_502)
        self.assertEqual(get_data["costs"]["COMBO-FULL"]["resolvedVia"], "combo_bom")
        self.assertIsNone(get_data["costs"]["COMBO-PARTIAL"])
        self.assertEqual(get_data["costs"]["CHILD-B"]["unitCostCents"], 2_500)

        # HTTP POST bulk productCodes
        bulk_body = json.dumps(
            {
                "productCodes": ["COMBO-FULL", "COMBO-PARTIAL", "COMBO-MIXED-CCY"],
                "targetDate": "2026-04-15",
            },
            separators=(",", ":"),
        ).encode("utf-8")
        bulk_resp = self.client.post(
            "/api/erp-reference/cost-history/lookup",
            data=bulk_body,
            content_type="application/json",
            headers=signed_headers(
                "/api/erp-reference/cost-history/lookup",
                method="POST",
                body=bulk_body,
                role="viewer",
                request_id="bom-post-bulk-1",
            ),
        )
        self.assertEqual(bulk_resp.status_code, 200, bulk_resp.content)
        bulk_data = bulk_resp.json()
        self.assertEqual(bulk_data["matchedCount"], 1)
        self.assertEqual(bulk_data["costs"]["COMBO-FULL"]["unitCostCents"], 6_502)
        self.assertIsNone(bulk_data["costs"]["COMBO-PARTIAL"])
        self.assertIsNone(bulk_data["costs"]["COMBO-MIXED-CCY"])

        # HTTP POST queries across multiple targetDates
        queries_body = json.dumps(
            {
                "queries": [
                    {"productCode": "COMBO-FULL", "targetDate": "2026-04-15"},
                    {"productCode": "COMBO-FULL", "targetDate": "2026-07-01"},
                    {"productCode": "COMBO-PARTIAL", "targetDate": "2026-04-15"},
                ]
            },
            separators=(",", ":"),
        ).encode("utf-8")
        queries_resp = self.client.post(
            "/api/erp-reference/cost-history/lookup",
            data=queries_body,
            content_type="application/json",
            headers=signed_headers(
                "/api/erp-reference/cost-history/lookup",
                method="POST",
                body=queries_body,
                role="viewer",
                request_id="bom-post-queries-1",
            ),
        )
        self.assertEqual(queries_resp.status_code, 200, queries_resp.content)
        q_data = queries_resp.json()
        self.assertEqual(q_data["matchedCount"], 1)
        self.assertEqual(q_data["results"][0]["unitCostCents"], 6_502)
        self.assertEqual(q_data["results"][0]["effectiveCost"]["sourceKind"], "combo_bom")
        self.assertIsNone(q_data["results"][1]["unitCostCents"])
        self.assertIsNone(q_data["results"][1]["effectiveCost"])
        self.assertIsNone(q_data["results"][2]["unitCostCents"])

    def test_combo_bom_zero_cost_child_nested_combo_and_invalid_quantity_guards(self) -> None:
        upsert_cost_version("CHILD-PRICED", "2026-01-01", 4_200)
        upsert_cost_version("CHILD-FREE-GIFT", "2026-01-01", 0, source_kind="manual_backfill")

        # 1) Child with unit_cost_cents == 0 (e.g. complimentary packaging/manual) is valid and contributes 0
        ErpComboItem.objects.create(
            parent_code="COMBO-WITH-ZERO",
            child_code="CHILD-PRICED",
            child_quantity_milli=1_000,
            source_row_number=1,
            last_import_batch_id="cb-edge",
        )
        ErpComboItem.objects.create(
            parent_code="COMBO-WITH-ZERO",
            child_code="CHILD-FREE-GIFT",
            child_quantity_milli=2_000,
            source_row_number=2,
            last_import_batch_id="cb-edge",
        )

        # 2) Single-level BOM only: nested combo-of-combo whose inner combo has no direct cost fails closed
        ErpComboItem.objects.create(
            parent_code="COMBO-OUTER",
            child_code="COMBO-WITH-ZERO",
            child_quantity_milli=1_000,
            source_row_number=3,
            last_import_batch_id="cb-edge",
        )

        resolved = resolve_effective_costs_with_combo_bom(
            ["COMBO-WITH-ZERO", "COMBO-OUTER"], "2026-04-01"
        )
        self.assertIn("COMBO-WITH-ZERO", resolved)
        self.assertEqual(resolved["COMBO-WITH-ZERO"]["unitCostCents"], 4_200)
        self.assertNotIn("COMBO-OUTER", resolved)

        # 3) Defensive guard against corrupted child_quantity_milli <= 0 -> fail closed
        bad_rows = [
            ErpComboItem(
                parent_code="COMBO-ZERO-QTY",
                child_code="CHILD-PRICED",
                child_quantity_milli=0,
                source_row_number=1,
                last_import_batch_id="cb-bad",
            ),
            ErpComboItem(
                parent_code="COMBO-NEG-QTY",
                child_code="CHILD-PRICED",
                child_quantity_milli=-1_000,
                source_row_number=2,
                last_import_batch_id="cb-bad",
            ),
        ]
        mock_qs = MagicMock()
        mock_qs.order_by.return_value = bad_rows
        with patch("erp_reference.cost_history.ErpComboItem.objects.filter", return_value=mock_qs):
            bad_resolved = resolve_effective_costs_with_combo_bom(
                ["COMBO-ZERO-QTY", "COMBO-NEG-QTY"], "2026-04-01"
            )
        self.assertEqual(bad_resolved, {})
