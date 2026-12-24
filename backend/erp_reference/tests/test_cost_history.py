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
    upsert_cost_version,
)
from erp_reference.errors import ErpReferenceApiError
from erp_reference.import_service import IMPORT_VERSION, import_payload
from erp_reference.models import ErpProductCostHistory, ErpReferenceWriteAuthority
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
