from __future__ import annotations

from datetime import date
import importlib
from unittest.mock import MagicMock

from django.test import TestCase

from erp_reference.cost_history import (
    get_effective_cost,
    get_effective_costs_bulk,
    list_cost_history,
    upsert_cost_version,
)
from erp_reference.errors import ErpReferenceApiError
from erp_reference.models import ErpProductCostHistory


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
