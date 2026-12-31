import json
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.db import connection, transaction, DatabaseError
from django.utils import timezone
from finance.target_service import _bump_revision
from finance.models import FinanceErpTarget, FinanceTarget, FinanceWriteAuthority
from sales.tests.factories import TEST_SECRET, signed_headers

@override_settings(DJANGO_PROCESS_ROLE="development")
@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
class ErpTargetApiTests(TestCase):
    def setUp(self):
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor: cursor.execute("SET CONSTRAINTS finance_source_revision_required DEFERRED")
        FinanceWriteAuthority.objects.filter(pk=1).update(status="postgres")
        self.payload = {"periodType": "month", "periodKey": "2026-10", "platform": "", "shopName": "", "salesTargetCents": 20000}

    def post(self, payload, request_id="target-1", role="admin"):
        url = "/api/finance/erp-targets"; body = json.dumps(payload, ensure_ascii=False)
        return self.client.post(url, data=body, content_type="application/json", headers=signed_headers(url, method="POST", body=body, request_id=request_id, role=role))

    def test_new_target_lands_in_master_table_and_replays(self):
        first = self.post(self.payload)
        self.assertEqual(first.status_code, 201, first.content)
        replay = self.post(self.payload)
        self.assertEqual(replay.status_code, 201, replay.content)
        self.assertEqual(replay["X-Teruisi-Write-Replay"], "1")
        self.assertEqual(FinanceTarget.objects.filter(category="").count(), 1)
        self.assertEqual(FinanceErpTarget.objects.count(), 0)
        url = "/api/finance/erp-targets?year=2026&month=2026-10"
        read = self.client.get(url, headers=signed_headers(url, role="viewer"))
        self.assertEqual(read.status_code, 200, read.content)
        self.assertEqual(read.json()["items"][0]["basis"], "erp_net_sales")

    def test_reader_cannot_write(self):
        response = self.post(self.payload, role="viewer")
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(FinanceTarget.objects.count(), 0)

    def test_postgres_legacy_table_keeps_its_revision_guard(self):
        # The master target table has no such trigger (no migration here); the retained legacy one does.
        if connection.vendor != "postgresql": self.skipTest("private PostgreSQL guard")
        now = timezone.now()
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS finance_source_revision_required IMMEDIATE")
            cursor.execute("SET CONSTRAINTS finance_source_revision_required DEFERRED")
        try:
            with self.assertRaises(DatabaseError), transaction.atomic():
                FinanceErpTarget.objects.create(id="legacy", period_type="month", period_key="2026-10", sales_target_cents=1,
                    created_at=now, updated_at=now, updated_by="t@example.test")
                with connection.cursor() as cursor: cursor.execute("SET CONSTRAINTS finance_source_revision_required IMMEDIATE")
        finally:
            with connection.cursor() as cursor: cursor.execute("SET CONSTRAINTS finance_source_revision_required DEFERRED")
        self.assertEqual(FinanceErpTarget.objects.count(), 0)

    def test_stale_version_and_identity_mutation_are_rejected(self):
        row = self.post(self.payload).json()["item"]
        updated = self.post({**self.payload, "id": row["id"], "expectedVersion": 1, "salesTargetCents": 30000}, "target-2")
        self.assertEqual(updated.status_code, 200, updated.content)
        stale = self.post({**self.payload, "id": row["id"], "expectedVersion": 1}, "target-3")
        self.assertEqual(stale.status_code, 409, stale.content)
        identity = self.post({**self.payload, "id": row["id"], "expectedVersion": 2, "periodKey": "2026-09"}, "target-4")
        self.assertEqual(identity.status_code, 409, identity.content)

    def test_missing_null_negative_duplicate_scope_are_not_zero(self):
        for index, payload in enumerate([{key: value for key, value in self.payload.items() if key != "salesTargetCents"}, {**self.payload, "salesTargetCents": None}, {**self.payload, "salesTargetCents": -1}, {**self.payload, "platform": "京东"}, {**self.payload, "expectedVersion": 1}]):
            response = self.post(payload, f"invalid-{index}")
            self.assertEqual(response.status_code, 400, response.content)
        self.post(self.payload)
        self.assertEqual(self.post(self.payload, "duplicate-identity").status_code, 409)

    def master(self, identifier, **extra):
        values = {"id": identifier, "period_type": "month", "period_key": "2026-10", "platform": "京东",
                  "shop_name": identifier, "category": "", "sales_target_cents": 0, "version": 4,
                  "created_at": "2026-10-01T00:00:00+00:00", "updated_at": "2026-10-01T00:00:00+00:00"}
        values.update(extra)
        return FinanceTarget.objects.create(**values)

    def read(self):
        url = "/api/finance/erp-targets?year=2026&month=2026-10"
        return self.client.get(url, headers=signed_headers(url, role="viewer"))

    def test_partial_update_keeps_other_metrics_and_manager(self):
        self.master("甲店", profit_target_cents=1, gross_margin_bps=2, small_margin_bps=3,
                    inventory_cleanup_target_cents=4, promotion_fee_ratio_bps=5,
                    stagnant_inventory_target_cents=6, manager="张三")
        listed = self.read().json()["items"][0]
        self.assertEqual((listed["id"], listed["version"], listed["salesTargetCents"]), ("甲店", 4, 0))
        self.assertEqual(listed["updatedAt"], "2026-10-01T00:00:00+00:00")
        response = self.post({**self.payload, "platform": "京东", "shopName": "甲店", "id": "甲店", "expectedVersion": 4, "salesTargetCents": 500})
        self.assertEqual(response.status_code, 200, response.content)
        row = FinanceTarget.objects.get(id="甲店")
        self.assertEqual((row.sales_target_cents, row.version, row.profit_target_cents, row.gross_margin_bps,
                          row.small_margin_bps, row.inventory_cleanup_target_cents, row.promotion_fee_ratio_bps,
                          row.stagnant_inventory_target_cents, row.manager), (500, 5, 1, 2, 3, 4, 5, 6, "张三"))

    def test_category_rows_and_half_identified_legacy_rows_are_not_exposed_or_editable(self):
        self.master("品类行", category="净水器")
        self.master("旧店", platform="")
        self.assertEqual(self.read().json()["items"], [])
        response = self.post({**self.payload, "platform": "京东", "shopName": "品类行", "id": "品类行", "expectedVersion": 4})
        self.assertEqual(response.status_code, 409, response.content)

    def test_read_accepts_1000_rows_and_rejects_more(self):
        FinanceTarget.objects.bulk_create([FinanceTarget(id=f"r{n}", period_type="month", period_key="2026-10",
            platform="京东", shop_name=f"店{n}", category="", created_at="x", updated_at="x") for n in range(1000)])
        self.assertEqual(len(self.read().json()["items"]), 1000)
        self.master("超额")
        self.assertEqual(self.read().status_code, 413)

    def test_company_wide_goal_is_accepted_on_the_target_page_and_not_a_legacy_gap(self):
        from finance.errors import FinanceApiError
        from finance.target_service import validate_target_payload
        base = {"periodType": "month", "periodKey": "2026-10", "platform": "", "shopName": "", "category": "净水器"}
        self.assertEqual(validate_target_payload(base)["category"], "")
        for half in ({**base, "platform": "京东"}, {**base, "shopName": "甲店"}):
            with self.assertRaises(FinanceApiError):
                validate_target_payload(half)
        from finance.analysis import get_finance_analysis
        from finance.models import FinanceMonth
        FinanceMonth.objects.create(month="2026-10", batch_id="b", sheet_name="s", business_name="n", source_file_name="a.xlsx",
            status="completed", imported_at="2026-11-01")
        _bump_revision("test-seed:month")
        self.master("公司", platform="", shop_name="", sales_target_cents=100)
        self.master("旧店", platform="")
        analysis = get_finance_analysis(requested_months=["2026-10"])
        self.assertEqual(analysis["targets"]["legacyCompatibility"]["excluded"], 1)

    def test_omitted_identity_never_creates_a_company_goal(self):
        payload = {key: value for key, value in self.payload.items() if key not in {"platform", "shopName"}}
        self.assertEqual(self.post(payload).status_code, 400)
        self.assertEqual(FinanceTarget.objects.count(), 0)
